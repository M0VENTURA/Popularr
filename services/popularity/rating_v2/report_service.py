"""V1 vs V2 comparison report for Star Rating Engine V2."""

from __future__ import annotations

import csv
import gzip
import io
import json
import logging
import os
import threading
from typing import Any

from helpers.config_helpers import get_state_directory
from sqlalchemy import text

from db.engine import db_session

logger = logging.getLogger(__name__)
_PREVIEW_SNAPSHOT_FILE = "rating_v2_preview_snapshot.jsonl.gz"

_COLUMNS = (
    "artist",
    "album",
    "title",
    "stars",
    "v2_stars",
    "v2_base_stars",
    "v2_demotion_reason",
    "v2_catalogue_identity",
    "v2_catalogue_size",
    "v2_single_override",
    "v2_catalogue_percentile",
    "v2_album_percentile",
    "v2_album_tier",
    "v2_album_strength",
    "v2_adjusted_score",
    "v2_single_confidence",
    "v2_five_star_route",
    "v2_reason",
    "v2_diagnostic",
    "v2_route_stars",
    "v2_final_stars",
    "rating_origin",
    "lb_signal_source",
    "lb_identity_suspect",
    "lb_identity_reason",
    "album_class",
    "stored_score_inputs",
    "listenbrainz_listens",
    "listenbrainz_users",
)

#: Metadata plus every report field stored in the preview snapshot.
PREVIEW_SNAPSHOT_KEYS = _COLUMNS + (
    "id",
    "disc_number",
    "track_number",
    "v2_proposed_stars",
    "rating_confidence",
)
_DB_COLUMNS = _COLUMNS + (
    "id",
    "disc_number",
    "track_number",
    "rating_confidence",
)


def preview_snapshot_path() -> str:
    return os.path.join(get_state_directory(), _PREVIEW_SNAPSHOT_FILE)


def write_preview_snapshot(rows: list[dict[str, Any]]) -> int:
    """Atomically write the preview snapshot; never touches the database."""
    path = preview_snapshot_path()
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp_path = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    count = 0
    try:
        with gzip.open(tmp_path, "wt", encoding="utf-8", compresslevel=1) as handle:
            for row in rows or []:
                handle.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
                count += 1
        os.replace(tmp_path, path)
    finally:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
    return count


def clear_preview_snapshot() -> None:
    try:
        os.remove(preview_snapshot_path())
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.debug("Rating V2 preview snapshot clear failed: %s", exc)


def load_preview_snapshot() -> list[dict[str, Any]] | None:
    path = preview_snapshot_path()
    if not os.path.exists(path):
        return None
    rows: list[dict[str, Any]] = []
    try:
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                record = json.loads(line)
                if isinstance(record, dict):
                    rows.append(record)
    except Exception as exc:
        logger.warning("Rating V2 preview snapshot unreadable: %s", exc)
        return None
    return rows


def _snapshot_report_rows(
    snapshot_rows: list[dict[str, Any]],
    *,
    artist: str | None = None,
    album: str | None = None,
) -> list[dict[str, Any]]:
    filtered = []
    for row in snapshot_rows:
        if artist and str(row.get("artist") or "") != str(artist):
            continue
        if album and str(row.get("album") or "") != str(album):
            continue
        filtered.append(row)

    def _sort_number(value: Any) -> int:
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    filtered.sort(
        key=lambda row: (
            str(row.get("artist") or ""),
            str(row.get("album") or ""),
            _sort_number(row.get("disc_number")),
            _sort_number(row.get("track_number")),
        )
    )
    return filtered


def build_rating_v2_comparison_csv(
    *,
    artist: str | None = None,
    album: str | None = None,
    held_only: bool = False,
    only_review_low_confidence: bool = False,
) -> str:
    snapshot_rows = load_preview_snapshot()
    if snapshot_rows is not None:
        rows = _snapshot_report_rows(
            snapshot_rows, artist=artist, album=album
        )
    else:
        where = ["v2_computed_at IS NOT NULL"]
        params: dict[str, Any] = {}
        if artist:
            where.append("COALESCE(NULLIF(album_artist, ''), artist) = :artist")
            params["artist"] = artist
        if album:
            where.append("album = :album")
            params["album"] = album
        if held_only or only_review_low_confidence:
            where.append(
                "UPPER(COALESCE(v2_demotion_reason, '')) = 'REVIEW_LOW_CONFIDENCE'"
            )
        sql = (
            "SELECT " + ", ".join(_DB_COLUMNS) + " FROM tracks WHERE "
            + " AND ".join(where)
            + " ORDER BY COALESCE(NULLIF(album_artist, ''), artist), album, disc_number, track_number"
        )
        with db_session() as session:
            rows = session.execute(text(sql), params).fetchall() or []
        if held_only or only_review_low_confidence:
            rows = [
                row for row in rows
                if str(
                    (row._mapping if hasattr(row, "_mapping") else row).get("v2_demotion_reason")
                    or ""
                ).upper() == "REVIEW_LOW_CONFIDENCE"
            ]
    if (held_only or only_review_low_confidence) and snapshot_rows is not None:
        rows = [
            row for row in rows
            if str(row.get("v2_demotion_reason") or "").upper()
            == "REVIEW_LOW_CONFIDENCE"
        ]

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([
        "Artist",
        "Album",
        "Track",
        "Track ID",
        "Disc #",
        "Track #",
        "Current Stars",
        "Proposed Stars (pre-gate)",
        "V2 Stars",
        "Delta",
        "Held By Confidence Gate",
        "Rating Confidence",
        "V2 Base Stars",
        "V2 Demotion",
        "Catalogue Identity",
        "Catalogue Size",
        "Single Override",
        "Catalogue Percentile",
        "Album Percentile",
        "Album Tier",
        "Album Strength",
        "Adjusted Score",
        "Single Confidence",
        "5★ Route",
        "Reason",
        "Diagnostic",
        "LB Listens",
        "LB Users",
        "v2_route_stars",
        "v2_final_stars",
        "rating_origin",
        "lb_signal_source",
        "lb_identity_suspect",
        "lb_identity_reason",
        "album_class",
        "stored_score_inputs",
    ])
    for row in rows:
        if isinstance(row, dict):
            get_value = row.get
        elif hasattr(row, "_mapping"):
            get_value = row._mapping.get
        else:
            get_value = lambda key, default=None: row[key] if key in row else default
        current = int(get_value("stars") or 0)
        v2 = int(get_value("v2_stars") or 0)
        proposed = get_value("v2_proposed_stars")
        if proposed is None:
            proposed = v2
        demotion = str(get_value("v2_demotion_reason") or "")
        held = "yes" if demotion in {
            "REVIEW_LOW_CONFIDENCE", "REVIEW_NO_MATERIAL_EVIDENCE",
        } else ""
        writer.writerow([
            get_value("artist") or "",
            get_value("album") or "",
            get_value("title") or "",
            get_value("id") or "",
            get_value("disc_number") if get_value("disc_number") is not None else "",
            get_value("track_number") if get_value("track_number") is not None else "",
            current,
            proposed,
            v2,
            v2 - current if current or v2 else 0,
            held,
            _num(get_value("rating_confidence")),
            get_value("v2_base_stars") or "",
            demotion,
            get_value("v2_catalogue_identity") or "",
            get_value("v2_catalogue_size") or "",
            get_value("v2_single_override") or "",
            _pct(get_value("v2_catalogue_percentile")),
            _pct(get_value("v2_album_percentile")),
            get_value("v2_album_tier") or "",
            _num(get_value("v2_album_strength")),
            _pct(get_value("v2_adjusted_score")),
            get_value("v2_single_confidence") or "",
            get_value("v2_five_star_route") or "",
            get_value("v2_reason") or "",
            get_value("v2_diagnostic") or "",
            get_value("listenbrainz_listens") or 0,
            get_value("listenbrainz_users") or 0,
            get_value("v2_route_stars") if get_value("v2_route_stars") is not None else "",
            get_value("v2_final_stars") if get_value("v2_final_stars") is not None else "",
            get_value("rating_origin") or "",
            get_value("lb_signal_source") or "",
            (
                "yes"
                if get_value("lb_identity_suspect")
                else ""
            ),
            get_value("lb_identity_reason") or "",
            get_value("album_class") or "",
            _list_cell(get_value("stored_score_inputs")),
        ])
    return buffer.getvalue()


def _pct(value: Any) -> str:
    try:
        return f"{float(value):.4f}"
    except (TypeError, ValueError):
        return ""


def _num(value: Any) -> str:
    try:
        return f"{float(value):.4f}"
    except (TypeError, ValueError):
        return ""


def _list_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        text_value = value.strip()
        if not text_value or text_value in ("[]", "null", "None"):
            return ""
        try:
            value = json.loads(text_value)
        except Exception:
            return text_value
    if isinstance(value, (list, tuple, set)):
        return "; ".join(
            str(item).strip() for item in value if str(item or "").strip()
        )
    return str(value)


#: The confidence-gate hold reasons (see ``evidence.confidence_gate``).
HELD_BY_CONFIDENCE_REASONS: tuple[str, ...] = (
    "REVIEW_LOW_CONFIDENCE",
    "REVIEW_NO_MATERIAL_EVIDENCE",
)

#: Columns the per-artist confidence review reads.
_CONFIDENCE_REVIEW_COLUMNS = (
    "id",
    "title",
    "album",
    "disc_number",
    "track_number",
    "stars",
    "v2_stars",
    "v2_route_stars",
    "v2_final_stars",
    "v2_demotion_reason",
    "v2_reason",
    "v2_diagnostic",
    "v2_catalogue_percentile",
    "v2_album_percentile",
    "v2_album_tier",
    "v2_adjusted_score",
    "v2_single_confidence",
    "rating_origin",
    "rating_confidence",
    "listenbrainz_listens",
    "listenbrainz_users",
)


def artist_confidence_review(artist: str, *, limit: int = 500) -> dict[str, Any]:
    """One artist's tracks whose Rating V2 proposal was HELD by the confidence gate.

    The Rating V2 card in Config reports a library-wide "N proposed change(s)
    held by the confidence gate" count after a preview/apply. This is the
    per-artist DETAIL for the corrections page: the rows where the engine
    proposed a different star but the confidence gate kept the previous rating
    (``v2_demotion_reason`` = ``REVIEW_LOW_CONFIDENCE`` or
    ``REVIEW_NO_MATERIAL_EVIDENCE``), with the proposed vs applied star and the
    evidence behind it.

    ``v2_route_stars`` is the route's PROPOSAL (before the gate); ``stars`` /
    ``v2_final_stars`` is the rating that was actually kept.
    """
    name = str(artist or "").strip()
    if not name:
        return {
            "success": False,
            "error": "artist is required",
            "artist": "",
            "held": [],
            "held_count": 0,
        }
    reasons_placeholder = ", ".join(
        f":reason_{i}" for i in range(len(HELD_BY_CONFIDENCE_REASONS))
    )
    params: dict[str, Any] = {
        "artist": name,
        "limit": max(1, int(limit or 500)),
    }
    params.update(
        {f"reason_{i}": reason for i, reason in enumerate(HELD_BY_CONFIDENCE_REASONS)}
    )
    sql = (
        "SELECT " + ", ".join(_CONFIDENCE_REVIEW_COLUMNS) + " FROM tracks "
        "WHERE LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = LOWER(:artist) "
        f"  AND UPPER(COALESCE(v2_demotion_reason, '')) IN ({reasons_placeholder}) "
        "ORDER BY album, disc_number NULLS FIRST, track_number NULLS FIRST, title "
        "LIMIT :limit"
    )
    try:
        with db_session() as session:
            rows = session.execute(text(sql), params).fetchall() or []
    except Exception as exc:
        logger.warning("Artist rating-confidence read failed: %s", exc)
        return {
            "success": False,
            "error": str(exc),
            "artist": name,
            "held": [],
            "held_count": 0,
        }

    held: list[dict[str, Any]] = []
    for row in rows:
        mapping = row._mapping if hasattr(row, "_mapping") else row
        current = _as_int_safe(mapping.get("stars"))
        proposed = _as_int_safe(mapping.get("v2_route_stars"))
        if proposed is None:
            proposed = _as_int_safe(mapping.get("v2_stars"))
        held.append({
            "id": str(mapping.get("id") or ""),
            "title": str(mapping.get("title") or ""),
            "album": str(mapping.get("album") or ""),
            "disc_number": mapping.get("disc_number"),
            "track_number": mapping.get("track_number"),
            "stars": current if current is not None else 0,
            "proposed_stars": proposed if proposed is not None else (current or 0),
            "v2_stars": _as_int_safe(mapping.get("v2_stars")),
            "v2_final_stars": _as_int_safe(mapping.get("v2_final_stars")),
            "demotion_reason": str(mapping.get("v2_demotion_reason") or "").strip(),
            "reason": str(mapping.get("v2_reason") or "").strip(),
            "diagnostic": str(mapping.get("v2_diagnostic") or "").strip(),
            "rating_confidence": _float_or_none(mapping.get("rating_confidence")),
            "catalogue_percentile": _float_or_none(
                mapping.get("v2_catalogue_percentile")
            ),
            "album_percentile": _float_or_none(mapping.get("v2_album_percentile")),
            "album_tier": str(mapping.get("v2_album_tier") or "").strip(),
            "adjusted_score": _float_or_none(mapping.get("v2_adjusted_score")),
            "single_confidence": str(mapping.get("v2_single_confidence") or "").strip(),
            "rating_origin": str(mapping.get("rating_origin") or "").strip(),
            "lb_listens": _as_int_safe(mapping.get("listenbrainz_listens")) or 0,
            "lb_users": _as_int_safe(mapping.get("listenbrainz_users")) or 0,
        })

    return {
        "success": True,
        "artist": name,
        "held": held,
        "held_count": len(held),
    }


def _as_int_safe(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _float_or_none(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None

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
    "listenbrainz_listens",
    "listenbrainz_users",
)

#: Metadata plus every report field stored in the preview snapshot.
PREVIEW_SNAPSHOT_KEYS = _COLUMNS + ("disc_number", "track_number")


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
        sql = (
            "SELECT " + ", ".join(_COLUMNS) + " FROM tracks WHERE "
            + " AND ".join(where)
            + " ORDER BY COALESCE(NULLIF(album_artist, ''), artist), album, disc_number, track_number"
        )
        with db_session() as session:
            rows = session.execute(text(sql), params).fetchall() or []

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([
        "Artist",
        "Album",
        "Track",
        "Current Stars",
        "V2 Stars",
        "V2 Base Stars",
        "V2 Demotion",
        "Catalogue Identity",
        "Catalogue Size",
        "Single Override",
        "Delta",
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
        writer.writerow([
            get_value("artist") or "",
            get_value("album") or "",
            get_value("title") or "",
            current,
            v2,
            get_value("v2_base_stars") or "",
            get_value("v2_demotion_reason") or "",
            get_value("v2_catalogue_identity") or "",
            get_value("v2_catalogue_size") or "",
            get_value("v2_single_override") or "",
            v2 - current if current or v2 else 0,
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

"""Popularity statistics and eligibility helpers."""

from __future__ import annotations
from statistics import mean, median, stdev

import structlog

from services.catalog.album_classification_service import (
    is_bonus_track_title,
    should_exclude_track_from_stats,
)
from services.popularity.popularity_math import (
    ALBUM_RELATIVE_MIN_ALBUM_TRACKS,
    calculate_track_zscore,
)

logger = structlog.get_logger(__name__)


def _filter_bonus_rows(rows, *, duration_index: int = 3) -> list:
    """Drop bonus/live/alternate track rows (by title) from a DB result set.

    A deluxe/expanded album carries extra live/acoustic/remix cuts whose low
    scores would drag the album baseline down and inflate every core track's
    relative z.  DB rows carry no ``is_live``/``album_context_live`` flags, so
    the same title-pattern check used by the star-rating merges
    (``is_bonus_track_title``) is applied here, PLUS explicit ``bonus``
    markers ("(Bonus Track)", "[Bonus]", "Bonus Cut") that the shared
    ``ALT_TRACK_PATTERNS`` does not cover — a deluxe edition's bonus cuts
    must not compress the album median or shrink the MAD used for z-scores.
    Ambient interludes / skits (``duration < statistics.exclude_from_median_below_seconds``,
    default 90s) are excluded too — a 30-second ambient piece must not
    compress the album median or shrink the MAD used for z-scores.
    """
    import re as _re

    from services.popularity.popularity_config import get_exclude_from_median_below_seconds

    floor = get_exclude_from_median_below_seconds() or 0.0
    out = []
    for row in (rows or []):
        title = str(row[0] or "")
        if is_bonus_track_title(title):
            continue
        if _re.search(r"\bbonus\b", title, _re.IGNORECASE):
            continue
        if floor > 0:
            try:
                _dur = float(row[duration_index] if len(row) > duration_index else 0)
            except (TypeError, ValueError):
                _dur = 0.0
            if 0 < _dur < floor:
                continue
        out.append(row)
    return out


def calculate_album_stats(
    conn,
    artist: str,
    album: str,
    track_rows: list[dict] | None = None,
) -> tuple[float, float, list[float]]:
    """Return (mean, stdev, values) of popularity scores for an album.

    Bonus/alternate/live tracks (flagged by title pattern) are excluded from
    the distribution, mirroring ``finalise_stage``'s star-rating baseline and
    ``scan_stage_runner._album_reference_scores``.  Ambient interludes / skits
    (``duration < statistics.exclude_from_median_below_seconds``, default 90s)
    are excluded too.  When fewer than 3 core tracks remain (a genuine live
    album flags everything), the full tracklist is used — a live album is
    scored against itself.

    ``conn`` is kept for backward compatibility — the query runs on its own
    SQLAlchemy session unless the caller supplies already-loaded ``track_rows``.
    """
    from sqlalchemy import text as _text
    from db.engine import db_session as _db_session
    try:
        if track_rows is not None:
            rows = [
                (
                    row.get("title"),
                    row.get("final_score")
                    if row.get("final_score") is not None
                    else row.get("popularity_score", row.get("popularity")),
                    None,
                    row.get("duration"),
                )
                for row in track_rows
                if row.get("title") is not None
            ]
        else:
            with _db_session() as session:
                rows = session.execute(
                    _text("""
                        SELECT title, final_score, NULL, duration FROM tracks
                        WHERE COALESCE(NULLIF(album_artist, ''), artist) = :artist
                          AND album = :album
                          AND final_score > 0
                    """),
                    {"artist": artist, "album": album},
                ).fetchall() or []
    except Exception as exc:
        logger.debug(
            "[POPULARITY_STATS] Album stats session error",
            artist=artist,
            album=album,
            error=str(exc),
        )
        return 0.0, 0.0, []

    rows = [row for row in rows if float(row[1] or 0) > 0]
    values = [float(row[1] or 0) for row in rows]
    core_values = [float(row[1] or 0) for row in _filter_bonus_rows(rows) if float(row[1] or 0) > 0]
    if len(core_values) >= ALBUM_RELATIVE_MIN_ALBUM_TRACKS:
        values = core_values

    if not values:
        logger.debug(
            "[POPULARITY_STATS] No valid score tracks found for album",
            artist=artist,
            album=album,
        )
        return 0.0, 0.0, []

    avg = mean(values)
    sd = stdev(values) if len(values) > 1 else 0.0
    logger.debug(
        "[POPULARITY_STATS] Album stats",
        artist=artist,
        album=album,
        mean=avg,
        stdev=sd,
        count=len(values),
    )

    return avg, sd, values


def calculate_artist_stats(conn, artist: str) -> tuple[float, float, list[float]]:
    """Return (mean, stdev, values) of popularity scores for an artist.

    Interludes / skits (``duration < statistics.exclude_from_median_below_seconds``)
    are excluded from the artist distribution too, so ambient tracks cannot
    compress the artist-wide median/MAD.

    ``conn`` is kept for backward compatibility — the query runs on its own
    SQLAlchemy session.
    """
    from sqlalchemy import text as _text
    from db.engine import db_session as _db_session
    try:
        with _db_session() as session:
            result = session.execute(
                _text("""
                    SELECT title, final_score, NULL, duration FROM tracks
                    WHERE COALESCE(NULLIF(album_artist, ''), artist) = :artist
                      AND final_score > 0
                """),
                {"artist": artist},
            )
            rows = result.fetchall() or []
    except Exception as exc:
        logger.debug(
            "[POPULARITY_STATS] Artist stats session error",
            artist=artist,
            error=str(exc),
        )
        return 0.0, 0.0, []

    values = [float(row[1] or 0) for row in _filter_bonus_rows(rows) if float(row[1] or 0) > 0]
    if not values:
        logger.debug(
            "[POPULARITY_STATS] No valid score tracks found for artist",
            artist=artist,
        )
        return 0.0, 0.0, []

    avg = mean(values)
    sd = stdev(values) if len(values) > 1 else 0.0
    logger.debug(
        "[POPULARITY_STATS] Artist stats",
        artist=artist,
        mean=avg,
        stdev=sd,
        count=len(values),
    )

    return avg, sd, values


def calculate_album_listener_stats(conn, artist: str, album: str) -> tuple[list[float], list[float]]:
    """Return ``(lastfm_listeners[], listenbrainz_listens[])`` for an album.

    Raw listener/listen counts per album track, used to build the album-local
    LF/LB distributions for single-detection's composite z-score.  Only
    positive counts are included (missing data is not signal).  Bonus/live
    tracks are excluded from the distributions (deluxe-edition padding must
    not compress the core tracks' z) with the same fallback as
    ``calculate_album_stats``: when fewer than 3 core tracks remain, the full
    tracklist is used.  ``conn`` is kept for backward compatibility — the
    query runs on its own SQLAlchemy session.
    """
    from sqlalchemy import text as _text
    from db.engine import db_session as _db_session
    try:
        with _db_session() as session:
            result = session.execute(
                _text("""
                    SELECT title, lastfm_listeners, listenbrainz_listens, duration FROM tracks
                    WHERE COALESCE(NULLIF(album_artist, ''), artist) = :artist
                      AND album = :album
                """),
                {"artist": artist, "album": album},
            )
            rows = result.fetchall() or []
    except Exception as exc:
        logger.debug(
            "[POPULARITY_STATS] Album listener session error",
            artist=artist,
            album=album,
            error=str(exc),
        )
        return [], []

    lf_listeners: list[float] = []
    lb_listens: list[float] = []
    source_rows = _filter_bonus_rows(rows, duration_index=3)

    for row in source_rows:
        _lf = float(row[1] or 0)
        _lb = float(row[2] or 0)
        if _lf > 0:
            lf_listeners.append(_lf)
        if _lb > 0:
            lb_listens.append(_lb)

    if len(lf_listeners) < ALBUM_RELATIVE_MIN_ALBUM_TRACKS or len(lb_listens) < ALBUM_RELATIVE_MIN_ALBUM_TRACKS:
        # Live album / over-filtered: fall back to the full tracklist so a
        # legitimate live album is still scored against its own tracklist.
        lf_listeners = []
        lb_listens = []
        for row in rows or []:
            _lf = float(row[1] or 0)
            _lb = float(row[2] or 0)
            if _lf > 0:
                lf_listeners.append(_lf)
            if _lb > 0:
                lb_listens.append(_lb)
    return lf_listeners, lb_listens


"""The album-save primitives, shared by the page and the recheck.

⭐⭐ WHY THIS MODULE EXISTS.

The album page's save lives inline in ``routes/ui_routes.album_detail`` and parses
a form. Two other callers need to apply the SAME changes without a form:

  * "Recheck all" on the Activity page, which re-runs a stashed recommendation;
  * anything else that holds a proposal rather than a POST body.

Before this module the choice was "copy the save logic" or "call the route",
and both are wrong: a copy silently diverges from the page (the page would gain
a behaviour the recheck lacks), and the route cannot be called without a request.

So the MECHANISM lives here — genre fill, bulk payload write, the authority
stamp — and each caller keeps only its own INPUT PARSING. The page still decides
what a form means; the recheck decides what a proposal means. What they share is
how the result is written.

⚠️ THESE ARE MOVED, NOT REWRITTEN. Behaviour must be identical to what the page
did before; ``routes/ui_routes`` now imports them from here so there is one
implementation rather than two.
"""

from __future__ import annotations

import re
from typing import Any

import structlog

#: Imported at module level so a caller (and a test) can patch it here and have
#: the batch writer observe the patch. A function-local import would bind a fresh
#: reference on every call and silently defeat ``monkeypatch.setattr``.
from db.repositories.popularity_repository import upsert_tracks_bulk

from services.enrichment.genre_sources import GENRE_EVIDENCE_COLUMNS

logger = structlog.get_logger(__name__)

#: Per-track genre-evidence columns. A track with ANY of these keeps its own
#: genres; the album list is only ever a FILL. ``genres`` is the track's own
#: current value (kept so a fill never clobbers it); the provider columns are
#: the allowed consensus sources only — no Navidrome/lastfm/spotify/essentia.
TRACK_GENRE_EVIDENCE_FIELDS: tuple[str, ...] = (
    ("genres",) + GENRE_EVIDENCE_COLUMNS + ("manual_genres",)
)


def has_genre_value(raw: Any) -> bool:
    """True when a stored genre column actually holds genres.

    JSONB columns come back as lists, TEXT as strings; empty containers and the
    literal markers ``[]`` / ``null`` count as no evidence at all.
    """
    if raw is None:
        return False
    if isinstance(raw, (list, tuple, set)):
        return any(str(v).strip() for v in raw)
    if isinstance(raw, dict):
        return bool(raw)
    text_val = str(raw).strip()
    if not text_val:
        return False
    return text_val.casefold() not in {"[]", "{}", "null", "none"}


def track_keeps_its_own_genres(
    track: dict[str, Any],
    staged: dict[str, Any] | None = None,
) -> bool:
    """Whether this track's genres outrank the album's genre list.

    "Genres attached to tracks for MusicBrainz, Last.fm, etc should have a
    greater preference than genres saved to albums." A track with ANY genre
    evidence of its own keeps it; only a track with no genres at all receives the
    album's list — a fill, never an overwrite.

    ``staged`` is the Lookup-MBID review for this track: a per-track
    ``musicbrainz_genres`` lands in its column later in the SAME pass, so it must
    count as evidence now — otherwise the album list wins the race and the
    reviewed value arrives next to a ``genres`` that contradicts it.
    """
    if any(has_genre_value(track.get(field)) for field in TRACK_GENRE_EVIDENCE_FIELDS):
        return True
    return bool(staged) and has_genre_value(staged.get("musicbrainz_genres"))


def apply_album_track_genres_batch(
    track_ids: list[Any], genres_str: str,
) -> tuple[int, int]:
    """Fill the album genre list onto many bare tracks in ONE UPDATE.

    The per-track ``update_track_genres`` opened a session and committed for
    every track, so a 100-track compilation paid 100 commits inside the save
    request — the reported timeout. All these tracks receive the same value, so
    one statement is both correct and O(1).

    Returns ``(rows_written, failed)``.
    """
    ids = [str(value).strip() for value in track_ids or [] if str(value or "").strip()]
    if not ids:
        return 0, 0

    genres_list = [
        g.strip()
        for g in re.split(r"[,;/\\]+", genres_str)
        if g.strip()
    ]
    try:
        from services.enrichment.genre_aggregation_service import (
            is_propagatable_genre,
        )
    except Exception as exc:
        logger.debug("Album save: affiliation filter unavailable", error=str(exc))
        is_propagatable_genre = _fallback_is_affiliation_tag

    genres_list = [g for g in genres_list if is_propagatable_genre(g)]
    if not genres_list:
        return 0, 0

    from sqlalchemy import text

    placeholders = ", ".join(f":g{i}" for i in range(len(ids)))
    import json as _json

    params: dict[str, Any] = {
        "genres": ", ".join(genres_list),
        "genre_source_groups": _json.dumps(
            {g: ["manual"] for g in genres_list}, ensure_ascii=False
        ),
        **{f"g{i}": value for i, value in enumerate(ids)},
    }
    try:
        # Use the repository's engine session, exactly like the per-track
        # helper this replaces: the route's ``db_session`` may be a read-only
        # fake in tests, and the write must still reach the real rows.
        from db.engine import db_session as _db_session

        with _db_session() as session:
            result = session.execute(
                text(
                    "UPDATE tracks SET genres = :genres, "
                    "genre_source = 'user_manual', "
                    "genre_source_groups = :genre_source_groups "
                    f"WHERE CAST(id AS TEXT) IN ({placeholders})"
                ),
                params,
            )
            return int(getattr(result, "rowcount", 0) or 0), 0
    except Exception as exc:
        logger.warning(
            "Album save: batched genre write FAILED",
            tracks=len(ids), error=str(exc),
        )
        return 0, 1


#: Tags that describe a recording, never an album, used when the real
#: affiliation filter cannot be imported. Copied from
#: ``routes/ui_routes._FALLBACK_AFFILIATION_FILTER`` so the two cannot disagree.
_FALLBACK_AFFILIATION_FILTER = frozenset({
    "cover", "live", "acoustic", "unplugged", "remix", "remixed",
    "instrumental", "comedy", "orchestral", "symphonic", "soundtrack",
    "christmas", "holiday",
})


def _fallback_is_affiliation_tag(genre: Any) -> bool:
    """Stand-in for ``is_propagatable_genre`` when that import fails.

    Copied verbatim from ``routes/ui_routes._fallback_is_affiliation_tag``: the
    batch genre write must keep behaving identically, and an unavailable filter
    must degrade to the same small hardcoded list rather than accepting
    everything.
    """
    return str(genre or "").strip().lower() in _FALLBACK_AFFILIATION_FILTER


def persist_album_track_payloads(
    payloads: list[dict[str, Any]],
    *,
    write_bulk: Any = None,
) -> tuple[int, int]:
    """Write every collected track payload in ONE session + commit.

    Returns ``(updated, failed)``.

    ⚠️ ONE TRANSACTION, NOT ONE PER ROW. A fresh session + commit per track made
    a 14-track album spend ~68 s in the DB loop. ``upsert_tracks_bulk`` runs the
    album through a single session and wraps each row in a SAVEPOINT, so one
    malformed row cannot abort the rest (PostgreSQL aborts the whole transaction
    on a failed statement otherwise).

    Counting is all-or-nothing at the BATCH level: ``upsert_tracks_bulk`` returns
    False when ANY row failed. Reporting the batch as a FAILURE rather than a
    no-op is deliberate — a refused write must never read as "No changes were
    made."

    ``write_bulk`` lets a caller supply the writer. The album page passes its own
    module-level reference so ``monkeypatch.setattr(ui_routes,
    "upsert_tracks_bulk", …)`` still reaches the call — the save-phase tests stub
    it to count transactions, and a hard-local import would silently defeat them.
    """
    if not payloads:
        return 0, 0
    writer = write_bulk or upsert_tracks_bulk
    try:
        if writer(payloads):
            # The DB correction is authoritative even if a later FILE write
            # fails. Mark it before the file phase so a stale Navidrome import
            # can never reverse it; a verified import clears the mark only when
            # it observes the corrected values.
            try:
                from services.scanning.reconciliation import (
                    mark_local_tags_written_for_track_ids,
                )

                mark_local_tags_written_for_track_ids(
                    [str(p.get("id")) for p in payloads if p.get("id")]
                )
            except Exception as exc:
                logger.debug("Album save metadata authority stamp failed", error=str(exc))
            return len(payloads), 0
        return 0, len(payloads)
    except Exception as db_err:
        logger.warning(
            "Album save: bulk DB update FAILED",
            track_count=len(payloads), error=str(db_err),
        )
        return 0, len(payloads)


def apply_track_field_payloads(
    payloads: list[dict[str, Any]], *, genres: str = "",
) -> dict[str, int]:
    """Apply a batch of per-track DB payloads plus an optional album genre fill.

    The one entry point both callers use: it writes the payloads transactionally
    and fills the album's genre list onto the ids the caller decided are bare.

    ``payloads`` must already carry each track's ``id``; this function does not
    know which fields a caller is allowed to write (that is the caller's policy:
    the page's whitelist, the recheck's proposal fields).
    """
    if not payloads:
        return {"updated": 0, "failed": 0, "genres_written": 0, "genre_failed": 0}

    updated, failed = persist_album_track_payloads(payloads)

    genres_written = genre_failed = 0
    if genres:
        bare_ids = [
            str(p.get("id"))
            for p in payloads
            if p.get("id") and not has_genre_value(p.get("genres"))
        ]
        if bare_ids:
            genres_written, genre_failed = apply_album_track_genres_batch(
                bare_ids, genres
            )

    return {
        "updated": updated,
        "failed": failed,
        "genres_written": genres_written,
        "genre_failed": genre_failed,
    }

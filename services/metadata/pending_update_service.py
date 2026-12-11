"""Persisted MusicBrainz recommendations awaiting the user's decision.

When a scan would NOT update metadata (``metadata_update.apply_during_scan`` is
off on the Config page) the recommendations it *would* have written are stashed
on the track rows (``tracks.pending_mb_updates``) instead of being applied.
Browsing the album — or the artist — then offers them with save/discard.

The column is not new: ``pending_mb_updates`` (TEXT) has existed since the
initial schema and ``routes/artist_routes.py::api_missing_overview`` already
reads it to list albums with gap updates.  Its documented purpose — *"persistent
MusicBrainz update banners"* — is exactly this.  It simply had no writer; this
module is that writer.

Stored shape (one JSON object per track row that has something to recommend)::

    {
      "version": 1,
      "release_mbid": "…",
      "release_group_mbid": "…",
      "release_title": "…",
      "stashed_at": "2026-09-23T12:00:00",
      "album_changes": [{"field", "label", "current", "proposed"}, …],
      "changes":       [{"field", "label", "current", "proposed"}, …]
    }

``changes`` are that track's own proposals; ``album_changes`` are the album-wide
ones, repeated on every row so a reader never has to decide which row is
"first".  They are small strings and the read path de-duplicates.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from typing import Any

import structlog
from sqlalchemy import text

from db.engine import db_session

#: Rate limit for the dashboard poll's warning while the database is down.
_last_pending_warn_at = 0.0

logger = structlog.get_logger(__name__)

#: Current envelope version. Bump only for an incompatible shape change — a
#: reader that meets an unknown version skips the row rather than guessing.
_ENVELOPE_VERSION = 1

_ALBUM_TRACK_IDS_SQL = """
    SELECT CAST(id AS TEXT) AS id
    FROM tracks
    WHERE LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = LOWER(:artist)
      AND LOWER(COALESCE(album, '')) = LOWER(:album)
"""

#: Every row carrying a stashed envelope. Bounded by the number of albums still
#: awaiting a decision, which is small — only albums the user has NOT resolved.
_ALBUMS_PENDING_SQL = """
    SELECT
        COALESCE(NULLIF(album_artist, ''), artist) AS artist,
        album,
        CAST(id AS TEXT) AS id,
        title,
        pending_mb_updates,
        mb_ignored_fields
    FROM tracks
    WHERE pending_mb_updates IS NOT NULL
      AND TRIM(pending_mb_updates) != ''
      AND album IS NOT NULL AND TRIM(album) != ''
"""


def _as_text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def stash_album_recommendations(
    artist: str,
    album: str,
    proposal: dict[str, Any],
) -> dict[str, Any]:
    """Persist a proposal so an album/artist page can offer it later.

    ``proposal`` is the return value of
    :func:`services.metadata.metadata_proposal_service.propose_album_metadata`.

    Clears any previous stashed recommendations for the album FIRST, so a track
    that is now up to date stops showing a stale banner — the same lifecycle the
    legacy comparison persistence used.
    """
    artist = _as_text(artist)
    album = _as_text(album)

    if not artist or not album:
        return {"stashed": 0, "cleared": 0, "reason": "artist and album are required"}
    if not isinstance(proposal, dict) or not proposal.get("success"):
        return {"stashed": 0, "cleared": 0, "reason": "proposal was not successful"}

    album_changes = proposal.get("album_changes") or []
    track_changes = {
        _as_text(entry.get("track_id")): (entry.get("changes") or [])
        for entry in (proposal.get("track_changes") or [])
        if _as_text(entry.get("track_id")) and (entry.get("changes") or [])
    }

    if not album_changes and not track_changes:
        return {
            "stashed": 0,
            "cleared": _clear_album(artist, album),
            "reason": "nothing to recommend",
        }

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    common = {
        "version": _ENVELOPE_VERSION,
        "release_mbid": _as_text(proposal.get("release_mbid")),
        "release_group_mbid": _as_text(proposal.get("release_group_mbid")),
        "release_title": _as_text(proposal.get("release_title")),
        "stashed_at": now,
        "album_changes": album_changes,
    }

    stashed = 0
    cleared = _clear_album(artist, album)

    with db_session() as session:
        # Every track of the album carries the albums-level block; a track with
        # its own changes carries those too. We must know the album's track ids
        # to write the album-level block onto rows that have no per-track change.
        rows = session.execute(
            text(_ALBUM_TRACK_IDS_SQL), {"artist": artist, "album": album}
        ).fetchall()
        track_ids = [_as_text(getattr(r, "id", None) or r[0]) for r in rows or []]

        # ⚠️ WRITE IN ID ORDER — a deadlock fix.
        #
        # Reported (PostgreSQL): this writer's single-row UPDATE on
        # '0Tr3u5…' deadlocked against the bulk tag stamp
        # (``mark_local_tags_written_for_track_ids``) updating the same row.
        # Both sides now acquire their row locks in ascending id order, so the
        # cycle cannot form. ``is_first`` is decided before sorting so the
        # album-level block still lands on a STABLE row (the lowest id), not on
        # whatever the query happened to return first.
        _album_block_row = min(track_ids) if track_ids else ""
        for track_id in sorted(track_ids):
            own_changes = track_changes.get(track_id) or []
            # Only rows with something to say are written — an album with only
            # album-level changes still needs one row to hang them on, so a
            # single stable row carries them and the rest are left clean.
            is_first = track_id == _album_block_row
            if not own_changes and not (album_changes and is_first):
                continue

            envelope = dict(common)
            envelope["changes"] = own_changes if own_changes else []
            if not is_first:
                # Avoid repeating the album block on rows that do not need it.
                envelope.pop("album_changes", None)

            try:
                session.execute(
                    text("""
                        UPDATE tracks
                        SET pending_mb_updates = :payload
                        WHERE CAST(id AS TEXT) = :track_id
                    """),
                    {"payload": json.dumps(envelope), "track_id": track_id},
                )
                stashed += 1
            except Exception as exc:
                logger.warning(
                    "Could not stash pending recommendations",
                    track_id=track_id, artist=artist, album=album, error=str(exc),
                )
        session.commit()

    logger.info(
        "[BACKGROUND_METADATA] Stashed MusicBrainz recommendations for review",
        artist=artist, album=album, stashed=stashed, cleared=cleared,
    )
    return {"stashed": stashed, "cleared": cleared, "reason": ""}


def _clear_album(artist: str, album: str) -> int:
    """Drop every stashed recommendation for the album.

    ⚠️ RETRIES A DEADLOCK. This is an album-wide UPDATE by predicate, and it
    deadlocked against the bulk ``INSERT … ON CONFLICT`` of the same album's
    tracks (reported PostgreSQL ``deadlock detected``). The loser redoes the
    clear.
    """
    def _run() -> int:
        with db_session() as session:
            result = session.execute(
                text("""
                    UPDATE tracks
                    SET pending_mb_updates = NULL
                    WHERE LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = LOWER(:artist)
                      AND LOWER(COALESCE(album, '')) = LOWER(:album)
                      AND pending_mb_updates IS NOT NULL
                """),
                {"artist": artist, "album": album},
            )
            session.commit()
            return int(result.rowcount or 0)

    try:
        from db.engine import run_with_deadlock_retry

        return run_with_deadlock_retry(_run)
    except Exception as exc:
        logger.warning(
            "Could not clear pending recommendations",
            artist=artist, album=album, error=str(exc),
        )
        return 0


def discard_album_recommendations(artist: str, album: str) -> dict[str, Any]:
    """Public discard — the album page's "Discard all" action."""
    cleared = _clear_album(_as_text(artist), _as_text(album))
    return {"success": True, "cleared": cleared}


def stash_track_title_recommendation(
    *,
    track_id: str,
    artist: str,
    album: str,
    current_title: str,
    proposed_title: str,
    release_mbid: str = "",
    release_title: str = "",
) -> bool:
    """Stash ONE track's unconfirmed MusicBrainz title proposal.

    The scan auto-applies a release-tracklist title ONLY when the match was
    position + length verified. When it was NOT (a title-keyed fallback, or a
    position match whose length was never verified), the title is offered for
    review instead: this writes a ``title`` change onto the track's
    ``pending_mb_updates`` envelope, which the dashboard's "metadata requiring
    approval" panel lists.

    MERGES into an existing envelope (a track may already carry
    recommendations from a prior recommend-only scan) and respects
    ``mb_ignored_fields``. Never clears the album — unlike
    ``stash_album_recommendations``, which owns the whole-album lifecycle.
    Returns True when a change was actually written.
    """
    track_id = _as_text(track_id)
    current_title = _as_text(current_title)
    proposed_title = _as_text(proposed_title)
    if not track_id or not proposed_title:
        return False

    # A proposal that differs only in typography is not a correction. Without
    # this, MusicBrainz's U+2010 hyphen re-stashed "So Long, Good-Bye" →
    # "So Long, Good‐Bye" on every scan and the approval panel never emptied.
    if current_title:
        try:
            from helpers.normalization_service import titles_match_for_review

            if titles_match_for_review(current_title, proposed_title):
                return False
        except Exception:
            pass

    try:
        with db_session() as session:
            row = session.execute(
                text("""
                    SELECT pending_mb_updates, mb_ignored_fields
                    FROM tracks
                    WHERE CAST(id AS TEXT) = :track_id
                """),
                {"track_id": track_id},
            ).fetchone()
            if not row:
                return False
            mapping = dict(row._mapping)
            ignored = mapping.get("mb_ignored_fields")
            if ignored:
                try:
                    parsed = json.loads(ignored) if isinstance(ignored, str) else ignored
                    if isinstance(parsed, list) and "title" in {str(i) for i in parsed}:
                        return False
                except (TypeError, ValueError):
                    pass

            envelope: dict[str, Any] = {}
            raw = mapping.get("pending_mb_updates")
            if raw:
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        envelope = parsed
                except (TypeError, ValueError):
                    envelope = {}

            if envelope.get("version") not in (None, _ENVELOPE_VERSION):
                # Unknown envelope: never touch it — writing over a shape we do
                # not understand could destroy a user's saved decisions.
                return False

            changes = [
                c for c in (envelope.get("changes") or [])
                if isinstance(c, dict) and str(c.get("field") or "") != "title"
            ]
            changes.append({
                "field": "title",
                "label": "Title",
                "current": current_title,
                "proposed": proposed_title,
            })

            envelope.update({
                "version": _ENVELOPE_VERSION,
                "release_mbid": _as_text(release_mbid) or _as_text(envelope.get("release_mbid")),
                "release_title": _as_text(release_title) or _as_text(envelope.get("release_title")),
                "stashed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "changes": changes,
            })

            session.execute(
                text("""
                    UPDATE tracks
                    SET pending_mb_updates = :payload,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE CAST(id AS TEXT) = :track_id
                """),
                {"payload": json.dumps(envelope), "track_id": track_id},
            )
            session.commit()
            return True
    except Exception as exc:
        logger.warning(
            "Could not stash track title recommendation",
            track_id=track_id,
            artist=artist, album=album, error=str(exc),
        )
        return False


def fetch_album_recommendations(artist: str, album: str) -> dict[str, Any]:
    """Read the album's stashed recommendations for rendering.

    Returns the album-level changes once, plus a per-track map, with the
    user's permanently-ignored fields (``mb_ignored_fields``) filtered out.
    """
    artist = _as_text(artist)
    album = _as_text(album)

    with db_session() as session:
        rows = session.execute(
            text("""
                SELECT CAST(id AS TEXT) AS id, title, pending_mb_updates,
                       mb_ignored_fields
                FROM tracks
                WHERE LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = LOWER(:artist)
                  AND LOWER(COALESCE(album, '')) = LOWER(:album)
                  AND pending_mb_updates IS NOT NULL
                  AND pending_mb_updates != ''
            """),
            {"artist": artist, "album": album},
        ).fetchall()

    album_changes: list[dict[str, Any]] = []
    track_changes: list[dict[str, Any]] = []
    release_mbid = ""
    release_title = ""

    for row in rows or []:
        mapping = dict(row._mapping)
        raw = mapping.get("pending_mb_updates")
        if not raw:
            continue
        try:
            envelope = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if not isinstance(envelope, dict):
            continue
        if envelope.get("version") not in (None, _ENVELOPE_VERSION):
            # Unknown envelope: skip rather than mis-render.
            continue

        if not release_mbid:
            release_mbid = _as_text(envelope.get("release_mbid"))
            release_title = _as_text(envelope.get("release_title"))

        if not album_changes:
            proposed = envelope.get("album_changes") or []
            if proposed:
                album_changes = _filter_ignored(proposed, mapping.get("mb_ignored_fields"))

        changes = _filter_ignored(
            envelope.get("changes") or [], mapping.get("mb_ignored_fields")
        )
        if changes:
            track_changes.append({
                "track_id": _as_text(mapping.get("id")),
                "title": _as_text(mapping.get("title")),
                "changes": changes,
            })

    return {
        "success": True,
        "album_changes": album_changes,
        "track_changes": track_changes,
        "release_mbid": release_mbid,
        "release_title": release_title,
        "counts": {
            "album_changes": len(album_changes),
            "tracks_changed": len(track_changes),
            "track_changes": sum(len(t["changes"]) for t in track_changes),
        },
        "has_any": bool(album_changes or track_changes),
    }


def fetch_albums_pending_review(limit: int = 50) -> list[dict[str, Any]]:
    """Albums whose stashed recommendations are still awaiting a decision.

    Backs the dashboard's "needs metadata approval" panel. An album leaves this
    list by itself once its review is SAVED, because the save path calls
    ``discard_album_recommendations`` (``routes/ui_routes.py``) — nothing has to
    be re-scanned for the panel to empty.

    ⭐ ONE query, grouped in Python. The recency key (``stashed_at``) lives
    INSIDE the JSON envelope rather than in its own column, so ordering happens
    here instead of in SQL; parsing JSON in a query would also bind this to one
    database dialect (the tests run on SQLite, production on PostgreSQL).

    Only albums that actually HAVE surviving changes are returned: an album
    whose every proposed field was since ignored would offer the user work that
    saves nothing.
    """
    try:
        with db_session() as session:
            rows = session.execute(text(_ALBUMS_PENDING_SQL)).fetchall()
    except Exception as exc:
        # The dashboard polls this. During a DB outage that meant a WARNING every
        # few seconds; keep one per minute and demote the rest.
        global _last_pending_warn_at
        _now = time.monotonic()
        if _now - _last_pending_warn_at >= 60.0:
            _last_pending_warn_at = _now
            logger.warning("Could not read pending recommendations", error=str(exc))
        else:
            logger.debug("Could not read pending recommendations", error=str(exc))
        return []

    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows or []:
        mapping = dict(row._mapping)
        artist = _as_text(mapping.get("artist"))
        album = _as_text(mapping.get("album"))
        if not artist or not album:
            continue

        try:
            envelope = json.loads(mapping.get("pending_mb_updates"))
        except (TypeError, ValueError):
            continue
        if not isinstance(envelope, dict):
            continue
        if envelope.get("version") not in (None, _ENVELOPE_VERSION):
            # Unknown envelope: skip rather than mis-report it.
            continue

        entry = grouped.setdefault(
            (artist.casefold(), album.casefold()),
            {
                "artist": artist,
                "album": album,
                "release_title": "",
                "release_mbid": "",
                "stashed_at": "",
                "album_changes": 0,
                "track_changes": 0,
                "tracks_changed": 0,
            },
        )
        entry["release_title"] = (
            entry["release_title"] or _as_text(envelope.get("release_title"))
        )
        entry["release_mbid"] = (
            entry["release_mbid"] or _as_text(envelope.get("release_mbid"))
        )
        # ISO-8601, so a plain string comparison orders it correctly.
        entry["stashed_at"] = max(
            entry["stashed_at"], _as_text(envelope.get("stashed_at"))
        )

        ignored = mapping.get("mb_ignored_fields")
        # The album block is written onto the FIRST track only, so take the
        # largest set seen rather than trusting whichever row is read first.
        entry["album_changes"] = max(
            entry["album_changes"],
            len(_filter_ignored(envelope.get("album_changes") or [], ignored)),
        )
        own = _filter_ignored(envelope.get("changes") or [], ignored)
        if own:
            entry["tracks_changed"] += 1
            entry["track_changes"] += len(own)

    albums: list[dict[str, Any]] = []
    for entry in grouped.values():
        total = int(entry["album_changes"]) + int(entry["track_changes"])
        if total <= 0:
            continue
        entry["change_count"] = total
        albums.append(entry)

    # Newest first. Two passes so the SECOND (recency) sort wins while the
    # first keeps artist/album as a stable tie-break — a single reverse sort
    # would flip the tie-break too.
    albums.sort(key=lambda a: (a["artist"].casefold(), a["album"].casefold()))
    albums.sort(key=lambda a: a.get("stashed_at") or "", reverse=True)

    try:
        capped = max(1, int(limit))
    except (TypeError, ValueError):
        capped = 50
    return albums[:capped]


def _is_typography_only_change(change: dict[str, Any]) -> bool:
    """True when a proposal differs only in typography, not in wording.

    MusicBrainz writes U+2010/U+2011/U+2013 where a file carries an ASCII
    hyphen (reported: ``So Long, Good-Bye`` → ``So Long, Good‐Bye``). That is
    the SAME title, so it must never be stashed or rendered as a correction.
    Title proposals use the shared review comparator (it also folds version and
    cover markers); every other text field folds Unicode punctuation, case and
    whitespace only, so a genuine edition difference is still surfaced.
    """
    current = _as_text(change.get("current"))
    proposed = _as_text(change.get("proposed"))
    if not current or not proposed or current == proposed:
        return current == proposed
    field = _as_text(change.get("field")).lower()
    try:
        from helpers.normalization_service import (
            normalize_unicode_punctuation,
            titles_match_for_review,
        )

        if field == "title":
            return bool(titles_match_for_review(current, proposed))
        left = " ".join(
            normalize_unicode_punctuation(current).casefold().split()
        )
        right = " ".join(
            normalize_unicode_punctuation(proposed).casefold().split()
        )
        return left == right
    except Exception:
        return False


def _filter_ignored(
    changes: list[Any],
    ignored_raw: Any,
) -> list[dict[str, Any]]:
    """Drop proposals whose field the user permanently ignored."""
    ignored: set[str] = set()
    if ignored_raw:
        try:
            parsed = json.loads(ignored_raw) if isinstance(ignored_raw, str) else ignored_raw
            if isinstance(parsed, list):
                ignored = {str(item) for item in parsed}
        except (TypeError, ValueError):
            ignored = set()

    kept: list[dict[str, Any]] = []
    for change in changes:
        if not isinstance(change, dict):
            continue
        field = _as_text(change.get("field"))
        if not field or field in ignored:
            continue
        # ⚠️ A typography-only difference is not a correction. Filtering it here
        # fixes BOTH fresh stashes and rows written before this rule existed, so
        # the dashboard/album review stops offering an endless no-op save.
        if _is_typography_only_change(change):
            continue
        kept.append(change)
    return kept


def fetch_artist_recommendations(artist: str) -> dict[str, Any]:
    """Aggregate an artist's stashed recommendations by album.

    Backs the artist page's per-album "N pending updates" summary.

    ⚠️ COUNTS SURVIVING CHANGES, not raw rows. A row whose only proposal was a
    typography-only title difference (``Good-Bye`` → ``Good‐Bye``) must not keep
    the album on the pending list; counting rows made it look like outstanding
    work that saving could never clear.
    """
    artist = _as_text(artist)
    with db_session() as session:
        rows = session.execute(
            text("""
                SELECT COALESCE(NULLIF(album_artist, ''), artist) AS artist,
                       album,
                       pending_mb_updates,
                       mb_ignored_fields
                FROM tracks
                WHERE LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = LOWER(:artist)
                  AND pending_mb_updates IS NOT NULL
                  AND pending_mb_updates != ''
            """),
            {"artist": artist},
        ).fetchall()

    counts: dict[str, int] = {}
    for row in rows or []:
        mapping = dict(row._mapping)
        album = _as_text(mapping.get("album"))
        if not album:
            continue
        try:
            envelope = json.loads(mapping.get("pending_mb_updates"))
        except (TypeError, ValueError):
            continue
        if not isinstance(envelope, dict):
            continue
        if envelope.get("version") not in (None, _ENVELOPE_VERSION):
            continue
        ignored = mapping.get("mb_ignored_fields")
        surviving = (
            len(_filter_ignored(envelope.get("album_changes") or [], ignored))
            + len(_filter_ignored(envelope.get("changes") or [], ignored))
        )
        if surviving:
            counts[album] = counts.get(album, 0) + 1

    albums = [
        {"album": album, "track_count": count}
        for album, count in counts.items()
    ]
    return {
        "success": True,
        "artist": artist,
        "albums": albums,
        "album_count": len(albums),
        "total": sum(a["track_count"] for a in albums),
    }

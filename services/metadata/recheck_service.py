"""Recheck albums sitting in "Needs Review" and auto-save the clean ones.

⭐⭐ WHY THIS EXISTS.

The queue is filled by the SCAN, which stashes what a metadata import WOULD
write. A stash only becomes a saved change when a human clicks through it, so
albums stashed before the auto-save rules existed have been waiting ever since —
for a decision the app can now make by itself.

"Recheck" re-runs the comparison for each queued album and saves the ones that
are now CLEAN. Clean does not mean "every field matches": it means the only
outstanding differences are the ordinary per-track field proposals the save path
already handles.

⚠️ WHAT IS *NOT* CLEAN, AND WHY IT MUST STAY IN THE QUEUE.

Auto-saving over these would destroy the one signal that something is wrong:

  * **The library holds significantly MORE tracks than the release.** That is a
    different edition, a split album, or a bonus disc. Writing the release's
    metadata onto it hides the mismatch instead of fixing it.
  * **A lot of the release is missing.** MusicBrainz's own tracklist includes
    bonus tracks, so a missing release-track is a real gap — unless it is one
    stray bonus. A quarter of the album absent is not a metadata problem.

Small tolerances are deliberate: one extra file or one absent bonus track is
ordinary and must not block a save.

⚠️ ONE SAVE IMPLEMENTATION, SHARED.

The album page's Save and this recheck both write through
``services.metadata.album_save_service``: the same genre fill, the same
one-transaction payload write, the same authority stamp. Before that module
existed the choice here was "copy the save logic" or "call the route", and both
are wrong — a copy silently diverges (the page gains a behaviour the recheck
lacks), and the route cannot be called without a request.

What stays per-caller is the INPUT: the page parses a form and applies its
whitelist; this decides what a stashed proposal means. What they share is how
the result is written.
"""

from __future__ import annotations

from typing import Any

import structlog

from services.metadata.album_save_service import (
    apply_track_field_payloads,
    track_keeps_its_own_genres,
)
from services.metadata.pending_update_service import (
    discard_album_recommendations,
    fetch_albums_pending_review,
)

logger = structlog.get_logger(__name__)

#: More on disk than the release, beyond this, means a different edition.
#:
#: Not zero: one bonus file, or a track MusicBrainz did not list, is ordinary.
_EXTRA_TRACKS_TOLERANCE = 1

#: Missing release-tracks beyond this are worth a human's eyes.
_MISSING_TRACKS_TOLERANCE = 2

#: Missing this FRACTION of the release is a real gap, not a stray bonus track.
_MISSING_FRACTION_LIMIT = 0.25

#: Below this many tracks a fraction means nothing — "1 of 3 missing" is 33% but
#: is also exactly what a one-track single looks like.
_MIN_TRACKS_FOR_FRACTION = 6


def assess_proposal(proposal: dict[str, Any]) -> tuple[bool, str]:
    """``(is_clean, reason)`` for one album's proposal.

    ``reason`` is shown to the user for anything that stays, so it says what is
    wrong in their terms rather than in ours.
    """
    if not proposal or not proposal.get("success"):
        return False, str((proposal or {}).get("error") or "the comparison failed")

    counts = proposal.get("counts") or {}
    total = int(counts.get("total_tracks") or 0)
    missing = proposal.get("missing") or []
    extra = proposal.get("extra") or []

    # ── More tracks on disk than the release lists ───────────────────────
    if len(extra) > _EXTRA_TRACKS_TOLERANCE:
        return False, (
            f"{len(extra)} tracks on disk are not in this release — "
            "probably a different edition"
        )

    # ── A lot of the release is missing ──────────────────────────────────
    if len(missing) > _MISSING_TRACKS_TOLERANCE:
        if total >= _MIN_TRACKS_FOR_FRACTION and total:
            if (len(missing) / total) >= _MISSING_FRACTION_LIMIT:
                return False, (
                    f"{len(missing)} of {total} tracks are missing from the "
                    "library — that needs a decision"
                )
        # A high absolute count is flagged even on a small album, where a
        # fraction alone would round a third of it away.
        if len(missing) > 4:
            return False, (
                f"{len(missing)} of {total} tracks are missing from the library"
            )

    return True, ""


def recheck_pending_albums(limit: int = 200) -> dict[str, Any]:
    """Re-compare every queued album; save the clean ones.

    Returns counts plus a per-album reason for everything that stayed, so the
    button can say WHY an album is still waiting instead of making the user open
    each one.

    ⚠️ BLOCKING — one MusicBrainz comparison and one save per album. The caller
    must run it off the event loop (``asyncio.to_thread``).
    """
    albums = fetch_albums_pending_review(limit=limit)

    checked = saved = needs_review = failed = 0
    reasons: list[dict[str, str]] = []

    # Lazy: the proposal service reaches back into the scan stack, and importing
    # it at module level would pull that in for every caller here.
    from services.metadata.metadata_proposal_service import propose_album_metadata

    for entry in albums:
        artist = str(entry.get("artist") or "").strip()
        album = str(entry.get("album") or "").strip()
        release_mbid = str(entry.get("release_mbid") or "").strip()

        if not artist or not album or not release_mbid:
            failed += 1
            reasons.append({
                "artist": artist,
                "album": album or "(unknown)",
                "reason": "no release id was recorded with the recommendation",
            })
            continue

        checked += 1
        try:
            proposal = propose_album_metadata(artist, album, release_mbid)
        except Exception as exc:
            logger.warning(
                "Recheck: comparison failed",
                artist=artist, album=album, release_mbid=release_mbid, error=str(exc),
            )
            failed += 1
            reasons.append({
                "artist": artist, "album": album, "reason": f"comparison failed: {exc}",
            })
            continue

        clean, reason = assess_proposal(proposal)
        if not clean:
            needs_review += 1
            reasons.append({"artist": artist, "album": album, "reason": reason})
            continue

        try:
            apply_clean_proposal(artist, album, proposal)
            saved += 1
        except Exception as exc:
            logger.warning(
                "Recheck: save failed", artist=artist, album=album, error=str(exc),
            )
            failed += 1
            reasons.append({
                "artist": artist, "album": album, "reason": f"save failed: {exc}",
            })

    logger.info(
        "Recheck of pending albums finished",
        checked=checked, saved=saved,
        needs_review=needs_review, failed=failed,
    )
    return {
        "success": True,
        "checked": checked,
        "saved": saved,
        "needs_review": needs_review,
        "failed": failed,
        "reasons": reasons,
    }


def apply_clean_proposal(
    artist: str,
    album: str,
    proposal: dict[str, Any],
    *,
    exclude_fields: frozenset[str] = frozenset(),
) -> None:
    """Save one CLEAN proposal, then clear its stash.

    Builds the per-track payloads from the proposal, then hands them to the
    SHARED writer. Album-level fields fan out across the album first; each
    track's own proposed fields follow. Anything the proposal does not mention is
    left alone — a recheck must not "normalise" a field nobody proposed.

    ``exclude_fields`` leaves named fields UNAPPLIED (they stay for review).
    The scan uses it for ``title``: a title rename that failed the confidence
    gate must not be written, while every other proposed change (recording and
    release-track identities, composer, …) IS applied in apply mode.

    ⚠️ GENRES ARE FILLED, NOT OVERWRITTEN. ``apply_track_field_payloads`` fills
    the album's genre list only onto ids with no genre evidence of their own, the
    same rule the page's save uses.
    """
    payloads: list[dict[str, Any]] = []

    for track in proposal.get("track_changes") or []:
        track_id = str(track.get("track_id") or "").strip()
        if not track_id:
            continue
        payload: dict[str, Any] = {"id": track_id}
        for change in track.get("changes") or []:
            field = str(change.get("field") or "").strip()
            if not field or field in exclude_fields:
                continue
            # ⚠️ Identity columns are set by the explicit match/merge actions,
            # never by "this field differs". A recheck that repointed them would
            # silently re-bind an album to a release nobody chose.
            if field in _IDENTITY_COLUMNS:
                continue
            if field == "disc_number" and (
                change.get("clear")
                or change.get("proposed") is None
                or str(change.get("proposed")).strip() == ""
            ):
                payload["disc_number"] = None
                continue
            payload[field] = change.get("proposed")
        if len(payload) > 1:
            payloads.append(payload)

    # Album-level values go through the same batch, keyed by every track id, so
    # one transaction covers the album's fields AND its per-track changes.
    album_level = _album_level_updates(proposal)
    if album_level:
        for track_id in _album_track_ids(artist, album):
            payloads.append({"id": track_id, **album_level})

    genres = str((album_level or {}).get("genres") or "").strip()
    if not payloads:
        discard_album_recommendations(artist, album)
        return

    result = apply_track_field_payloads(payloads, genres=genres)

    discard_album_recommendations(artist, album)

    if result.get("updated"):
        _sync_files([str(p.get("id")) for p in payloads if p.get("id")])


def _album_level_updates(proposal: dict[str, Any]) -> dict[str, Any]:
    """The proposed album-level values, as ``tracks`` columns."""
    updates: dict[str, Any] = {}
    for change in proposal.get("album_changes") or []:
        field = str(change.get("field") or "").strip()
        if field == "album_type":
            value = change.get("proposed")
            if value is None or str(value).strip() == "":
                continue
            # All three columns feed album-type reads; keeping them in step
            # stops the UI classifying an applied EP back as an album.
            updates["releasetype"] = value
            updates["musicbrainz_albumtype"] = value
            updates["spotify_album_type"] = value
            continue
        column = ALBUM_FIELD_COLUMNS.get(field)
        if not column or column in _IDENTITY_COLUMNS:
            continue
        value = change.get("proposed")
        # An empty proposal is "MusicBrainz says nothing", which must not blank a
        # value the album already carries.
        if value is None or str(value).strip() == "":
            continue
        if column == "genres":
            try:
                import json as _json
                from services.enrichment.genre_finalise import finalise_genres

                _final = finalise_genres(value, manual=True)
                updates["genres"] = ", ".join(_final.get("genres") or [])
                updates["genre_source"] = "user_manual"
                updates["genre_source_groups"] = _json.dumps(
                    _final.get("genre_source_groups") or {}, ensure_ascii=False
                )
                continue
            except Exception:
                pass
        updates[column] = value
    return updates


def _album_track_ids(artist: str, album: str) -> list[str]:
    """Every track id in the album, in a stable order."""
    from sqlalchemy import text

    from db.engine import db_session

    try:
        with db_session() as session:
            rows = session.execute(
                text(
                    "SELECT CAST(id AS TEXT) AS id FROM tracks "
                    "WHERE LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = LOWER(:artist) "
                    "  AND LOWER(COALESCE(album, '')) = LOWER(:album)"
                ),
                {"artist": artist, "album": album},
            ).fetchall()
    except Exception as exc:
        logger.warning(
            "Recheck: could not list album tracks",
            artist=artist, album=album, error=str(exc),
        )
        return []
    return [str(row[0]) for row in rows or [] if row and row[0]]


def _sync_files(track_ids: list[str]) -> None:
    """Write the new values to the audio files, through the shared writer.

    ⚠️ NEVER RAISES. The database is already correct and the stash already
    cleared; a tag write that fails (a network mount, a moved file) must not turn
    a successful recheck into a reported failure. The next scan re-syncs tags.
    """
    try:
        from routes.track_routes import _start_bulk_file_sync

        _start_bulk_file_sync(track_ids)
    except Exception as exc:
        logger.warning(
            "Recheck: file tag sync could not be started",
            tracks=len(track_ids), error=str(exc),
        )


#: Album-level proposal field -> ``tracks`` column, for the fan-out write.
#:
#: The same mapping ``routes/musicbrainz_routes._mb_album_column_map`` uses. It
#: is duplicated here rather than imported because that module is a Flask
#: blueprint and importing it would drag the whole route layer into a service.
#: ⚠️ Keep the two in step; a test asserts they agree.
ALBUM_FIELD_COLUMNS: dict[str, str] = {
    "album_title": "album",
    "album_artist": "album_artist",
    "album_release_title": "release_title",
    "album_originalyear": "originalyear",
    "release_year": "release_year",
    "album_type": "releasetype",
    "album_recordlabel": "recordlabel",
    "album_catalognumber": "catalognumber",
    "album_barcode": "barcode",
    "album_releasedate": "releasedate",
    "album_media": "media",
    "album_disctotal": "disctotal",
    "album_tracktotal": "tracktotal",
    "album_releasecountry": "releasecountry",
    "album_releasestatus": "releasestatus",
    "album_originaldate": "originaldate",
    "album_script": "script",
    "album_asin": "asin",
    "album_language": "language",
    "album_discsubtitle": "discsubtitle",
    "album_genres": "genres",
}

#: Identity columns a metadata recheck must NEVER rewrite. They are set by the
#: explicit match/merge actions, not by "this field differs".
_IDENTITY_COLUMNS = frozenset({
    "musicbrainz_albumid",
    "musicbrainz_album_mbid",
    "musicbrainz_releasegroupid",
    "musicbrainz_albumartistid",
    "musicbrainz_artistid",
})

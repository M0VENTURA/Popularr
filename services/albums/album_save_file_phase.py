"""The album save's FILE / COVER / DISK phase, behind a result boundary.

WHY THIS MODULE EXISTS
----------------------
``routes/ui_routes.album_detail`` used to own this phase inline: fetch the cover
image and store the ``album_art`` row, decide whether the album is big enough to
hand to the background service, then run the per-track tag writes (bounded) and
the cover embed under a budget derived from what was LEFT of the save's total.

That is orchestration, not routing — it reads no request and writes no flash —
so it lives here now, next to the DATABASE phase
(``services/albums/album_save_service.py``). The route's POST branch is reduced
to: parse → context → ``AlbumSaveCoordinator.save()`` (which calls this phase)
→ flashes/redirect.

THE BOUNDARY
------------
* :class:`AlbumFilePhaseContext` — plain data the route resolves (the file jobs
  the DB phase collected, the album's names before and after the save, the cover
  inputs, and the DB counters that decide whether Navidrome must rescan);
* :class:`AlbumFilePhaseResult` — what the request needs to flash, log and
  redirect (failure counts, whether the writes were queued or abandoned, the
  cover outcome and the per-step timings).

Nothing here reads the request, the form or a config object.

⚠️ THIS IS A MOVE, NOT A REWRITE. Ordering (tags → cover embed → rescan), the
concurrency cap, the crash isolation, both deadlines, the background threshold,
the budget arithmetic, every log line and the exact flash inputs are the
behaviour ``album_detail`` had. Every comment explaining a bug came with the
code.

REMAINING COUPLING (deliberate)
-------------------------------
* The ROUTE still owns the flashes and the redirect — they are request-scoped,
  and the messages must not claim files were written when the response gave up
  waiting for them (see ``AlbumFilePhaseResult.abandoned``).
* The route still owns the DB phase's budget; that one is a property of the
  request. Only the DISK budget (what is left of the total) moved.
* The tag writer's primitives are supplied through :class:`AlbumFilePhaseHooks`
  so a test that patches ``routes.ui_routes.update_file_tags`` (or
  ``build_tag_updates`` / ``resolve_music_file_path``) still reaches the call —
  the same reason ``AlbumSaveHooks`` exists in the DB phase.
* The phase's own seams (``_write_album_track_file_tags``,
  ``_write_album_track_files_bounded``, ``_run_album_file_sync_phases``,
  ``_resolve_album_cover_bytes``) are reachable as module attributes, which is
  where a test patches them. The ROUTE keeps no wrappers for them: it passes its
  tag-writer primitives and nothing else, so this module is the one
  implementation of each step.
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable

import structlog

from helpers.config_helpers import get_album_save_background_config
from helpers.logging_config import log_unified
from services.metadata.tag_file_service import (
    build_tag_updates,
    resolve_music_file_path,
    update_file_tags,
)

logger = structlog.get_logger(__name__)


#: Genre-family keys a tag payload can carry. They are dropped from every
#: FILE write the album save makes: the save — and the Lookup MBID review that
#: stages per-track values into it — may only write the DATABASE. Genres reach
#: the files from the popularity / finalise scan's
#: ``sync_album_file_tags`` (and from the two explicit genre actions,
#: ``apply_genres_to_album`` / ``bulk_tag_tracks``). The "Cover" marker is set
#: AFTER this strip and is unaffected — it is the cover convention, not genre
#: data.
_FILE_GENRE_TAG_FIELDS: tuple[str, ...] = (
    "genre",
    "genres",
    "musicbrainz_genres",
    "lastfm_genres",
    "lastfm_tags",
    "navidrome_genres",
    "manual_genres",
    "discogs_genres",
    "listenbrainz_genres",
    "essentia_genres",
    "spotify_genres",
    "audiodb_genres",
    "wikidata_genres",
)

#: How many of the album's audio files are rewritten at the same time.
#:
#: One write reads the file twice (``preserve_file_timestamps`` compares the
#: bytes before/after) and then rewrites it — measured at ~370ms for an 8MB
#: MP3 on a local disk, seconds each on a NAS. Doing that once per track in
#: sequence is what made an album-sized save outlive the same 100s timeout.
#: Four keeps the wall clock near a quarter of the sequential cost while
#: leaving the disk (and a network mount) enough headroom to stay fast.
_FILE_WRITE_CONCURRENCY = 4

#: How long the album save may spend FETCHING the cover image.
#:
#: The CAA client has a 10s per-request timeout, but a request is not the unit
#: that matters here: ``follow_redirects=True`` gives EVERY hop its own 10s, and
#: the resolver tries the release and then (on a miss) the release group, so the
#: sequence is unbounded in practice. ``_httpx.get(cover_url, timeout=10)`` on the
#: plain-URL branch has the same shape.
#:
#: This is the same defect the MusicBrainz backfill had — an ``await`` off the
#: event loop is not the same as an ``await`` UNDER A DEADLINE — so it gets the
#: same treatment, and for the same reason: a cover is additive. Losing it costs
#: one picture; waiting past the origin timeout costs the whole save.
_COVER_FETCH_DEADLINE_SECONDS = 12.0

#: How long the INLINE disk phase may run before the save responds without it.
#:
#: ⚠️ THE BACKSTOP. The phases above are individually bounded, but the disk phase
#: is the one whose cost is set by the USER'S STORAGE rather than by this code:
#: N file rewrites for the tags plus N more for the cover, at ~370ms each on a
#: local disk and seconds each on a network mount. Two albums of the same track
#: count can differ by an order of magnitude, which is why a per-phase deadline
#: cannot be tuned to be both safe and useful.
#:
#: So the budget is set against the thing that actually matters — the 100s
#: origin timeout — with room reserved for everything that runs before it
#: (backfill 15s + cover 12s + the database loop). Past the budget the response
#: goes back and the worker thread FINISHES ON ITS OWN: the tags still land, the
#: user is told they are still being written, and a later save or scan confirms
#: them. That is the same contract the MB backfill deadline already uses.
#:
#: This is a backstop, not the fix — the concurrent pools are what bring a
#: normal album comfortably inside it.
_INLINE_DISK_BUDGET_SECONDS = 45.0

#: Hard ceiling for the WHOLE save, kept under Cloudflare's 100s origin timeout
#: with headroom for the redirect + flash. The inline disk phase gets whatever
#: is left of this (capped by ``_INLINE_DISK_BUDGET_SECONDS``), so slow earlier
#: phases can no longer push the total past the 524 line. The database phase in
#: ``routes.ui_routes`` measures its own deadline against the same ceiling.
_SAVE_TOTAL_BUDGET_SECONDS = 85.0

#: The inline disk phase always gets at least this long, so a save never
#: abandons its tagging instantly just because the DB phase was slow.
_INLINE_DISK_MIN_SECONDS = 5.0

#: The mime type pushed when nothing better was resolved — the same default the
#: handler used, so a failed fetch leaves the cover phase in its old state.
_DEFAULT_COVER_MIME = "image/jpeg"


def inline_disk_budget(save_started: float | None, *, now: float | None = None) -> float:
    """Seconds the INLINE disk phase may run, measured against the save total.

    ``max(_INLINE_DISK_MIN_SECONDS, min(_INLINE_DISK_BUDGET_SECONDS,
    _SAVE_TOTAL_BUDGET_SECONDS - elapsed))``: what is LEFT of the total save
    budget, floor-ed so a slow DB phase cannot starve tagging entirely, and
    capped so it never becomes the whole window.

    ``save_started`` is the ``time.monotonic()`` of the request's start (``None``
    means "assume no time has been spent", which only a caller without a clock
    would pass). ``now`` is injectable so the arithmetic is testable.
    """
    if save_started is None:
        elapsed = 0.0
    else:
        elapsed = max(0.0, (time.monotonic() if now is None else now) - save_started)
    return max(
        _INLINE_DISK_MIN_SECONDS,
        min(_INLINE_DISK_BUDGET_SECONDS, _SAVE_TOTAL_BUDGET_SECONDS - elapsed),
    )


def _accepts_keyword(fn: Callable[..., Any], name: str) -> bool:
    """True when ``fn`` can be called with ``name=`` as a keyword.

    Used to stay compatible with a caller-supplied writer/test double that
    predates the ``hooks`` parameter. Anything un-introspectable is assumed to
    accept it (the production signature does).
    """
    try:
        parameters = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return True
    if name in parameters:
        return True
    return any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    )


def _runner_carrying(
    hooks: AlbumFilePhaseHooks,
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """The payload's ``runner``, with this save's ``hooks`` bound into it.

    ⚠️ WHY THIS EXISTS. ``payload["runner"]`` is called with ONE argument — by
    the inline ``asyncio.to_thread`` and by the background service's own thread
    alike — while the disk phase needs the caller's tag-writer primitives. If
    the runner were handed over bare, the inner per-file write would fall back
    to this module's DEFAULT primitives, so a route-supplied
    ``update_file_tags`` / ``resolve_music_file_path`` would be silently
    replaced (the save would write files for real in a test that stubbed them,
    and would stop honouring the route's own bindings in production).

    A runner that predates the ``hooks`` parameter (a test double) is passed
    through untouched, exactly as the per-file writer is.
    """
    runner = hooks.run_sync_phases
    if _accepts_keyword(runner, "hooks"):
        return functools.partial(runner, hooks=hooks)
    return runner


def _write_album_track_file_tags(
    track_id: Any,
    track: dict[str, Any],
    payload: dict[str, Any],
    *,
    strip_disc_numbers: bool,
    hooks: AlbumFilePhaseHooks | None = None,
) -> tuple[bool, str]:
    """Write one track's tags to its audio file. Returns ``(ok, file_path)``.

    Carries the conventions the DB payload cannot express:

    * the "Cover" genre, mirroring the standalone cover-detection area;
    * the single-disc ``disc_number=""`` clear — ``build_tag_updates`` drops
      empty values, so it must be pushed explicitly. This is ALBUM-WIDE and
      authoritative: a one-disc release has no meaningful disc position, so a
      stale "1" (or a staged value) on any track is cleared;
    * the Release Name → ``albumversion`` write/clear, for the same reason (see
      the comment on it below).
    """
    hooks = hooks or AlbumFilePhaseHooks()
    resolved = hooks.resolve_music_file_path(track.get("file_path"))
    if not resolved:
        return False, resolved
    try:
        # ⚠️ ALBUM FIELDS ARE AUTHORITATIVE FOR EVERY FILE, not just the fields
        # this form happened to change. The page's file job carries only the
        # edited payload; a stale frame the user did not touch in THIS save
        # (notably musicbrainz_albumid) survived and kept Navidrome splitting
        # the album. Fill the album-level values from the row too, then the
        # explicit clears below make the file match the DB exactly.
        _album_level_fields = {
            "album": track.get("album"),
            "album_artist": track.get("album_artist"),
            "albumartistsort": track.get("albumartistsort"),
            "year": track.get("year"),
            "originalyear": track.get("originalyear"),
            "originaldate": track.get("originaldate"),
            "release_year": track.get("release_year"),
            "releasedate": (
                track.get("releasedate")
                or track.get("release_year")
                or track.get("year")
            ),
            "release_title": track.get("release_title"),
            "releasetype": track.get("releasetype"),
            "releasestatus": track.get("releasestatus"),
            "releasecountry": track.get("releasecountry"),
            "recordlabel": track.get("recordlabel"),
            "catalognumber": track.get("catalognumber"),
            "barcode": track.get("barcode"),
            "media": track.get("media"),
            "asin": track.get("asin"),
            "script": track.get("script"),
            "language": track.get("language"),
            "musicbrainz_albumid": (
                track.get("musicbrainz_albumid")
                or track.get("musicbrainz_album_mbid")
            ),
            "musicbrainz_releasegroupid": track.get("musicbrainz_releasegroupid"),
            "musicbrainz_albumartistid": track.get("musicbrainz_albumartistid"),
            "musicbrainz_artistid": track.get("musicbrainz_artistid"),
        }
        # On a Various Artists compilation the TRACK artist id is the performer.
        # The album artist id (Various Artists, 89ad4ac3…) is NOT a valid track
        # artist id; older saves stamped it onto every track, which left the one
        # correctly-identified track looking like the outlier. Never write that
        # contamination back: remove the frame so the performer id can be filled
        # by the track/per-track metadata path.
        _track_artist_id = str(
            _album_level_fields.get("musicbrainz_artistid") or ""
        ).strip()
        _album_artist_id = str(
            _album_level_fields.get("musicbrainz_albumartistid") or ""
        ).strip()
        _album_artist_label = str(track.get("album_artist") or "").strip().casefold()
        _contaminated_artist_id = bool(
            _track_artist_id
            and _album_artist_id
            and _track_artist_id.casefold() == _album_artist_id.casefold()
            and _album_artist_label in {"various artists", "variousartist", "va"}
        )
        if _contaminated_artist_id:
            _album_level_fields["musicbrainz_artistid"] = ""
        _merged = {**{k: v for k, v in _album_level_fields.items() if v}, **payload}
        file_tags = hooks.build_tag_updates(_merged)
        if _contaminated_artist_id and not str(
            payload.get("musicbrainz_artistid") or ""
        ).strip():
            # The build drops empty values; push the explicit delete through.
            file_tags["musicbrainz_artistid"] = ""

        _effective_album_id = str(
            _merged.get("musicbrainz_albumid")
            or _merged.get("musicbrainz_album_mbid")
            or ""
        ).strip()
        _effective_group_id = str(
            _merged.get("musicbrainz_releasegroupid") or ""
        ).strip()
        # A release-group id stored as the release id is malformed (the Vitro
        # shape); never write it back as one.
        if (
            _effective_album_id
            and _effective_group_id
            and _effective_album_id.casefold() == _effective_group_id.casefold()
        ):
            _effective_album_id = ""
        # The row is the authority: an empty DB album id means the file's old
        # one must be DELETED, even when this save did not post that box.
        if not _effective_album_id:
            file_tags["musicbrainz_albumid"] = ""
            file_tags["musicbrainz_album_mbid"] = ""
        elif "musicbrainz_albumid" not in file_tags:
            file_tags["musicbrainz_albumid"] = _effective_album_id
        if not _effective_group_id:
            file_tags["musicbrainz_releasegroupid"] = ""
        # Genres never leave this path for the FILES: a Lookup MBID review
        # stages per-track ``musicbrainz_genres`` into the same payload, and
        # writing them here made the LOOKUP the genre writer — genres may only
        # be written to files by the popularity / finalise scan's sync. The DB
        # payload (Phase 2) is untouched: the values still land in the tables.
        for _genre_field in _FILE_GENRE_TAG_FIELDS:
            file_tags.pop(_genre_field, None)
        if payload.get("is_cover"):
            existing = file_tags.get("genres") or file_tags.get("genre")
            if isinstance(existing, list):
                if "cover" not in [str(g).lower() for g in existing]:
                    file_tags["genre"] = "; ".join([str(g) for g in existing] + ["Cover"])
            else:
                file_tags["genre"] = "Cover"
        if strip_disc_numbers:
            file_tags["disc_number"] = ""
        # ── The RELEASE NAME → the file's ALBUMVERSION frame ────────────────
        # ⚠️ ANOTHER FIELD THAT COULD NOT BE CLEARED, and the one that makes a
        # cleared Release Name come BACK.
        #
        # Two reasons it needed handling here rather than through
        # ``build_tag_updates``: ``release_title`` is not in that function's
        # column map at all (the FILE's name for it is ``albumversion``), and
        # that function deliberately DROPS empty values — so an explicit clear
        # could never reach the writer. Written explicitly, like the
        # single-disc ``disc_number`` clear above.
        #
        # Leaving the old frame in the file is not cosmetic: Navidrome reads
        # ``albumversion`` and appends it to the album NAME as a subtitle (see
        # ``strip_appended_album_version``), so a file still carrying the deleted
        # edition would re-clip a name the album page no longer shows.
        # ``albumversion`` in the payload wins when a caller supplies it directly.
        if "release_title" in payload and "albumversion" not in payload:
            file_tags["albumversion"] = str(payload.get("release_title") or "").strip()

        # ── Cleared identifiers must reach the FILE too ─────────────────────
        # ``build_tag_updates`` drops empty values, so an explicitly cleared
        # MBID never reached the writer. The old frame then survived in the
        # file, and a later Navidrome import could read it back and undo the
        # removal. Pushing "" is the writers' explicit "delete this frame"
        # signal (the same contract the disc/release-name clears above use).
        for _column, _tag_name in (
            ("musicbrainz_album_mbid", "musicbrainz_albumid"),
            ("musicbrainz_albumid", "musicbrainz_albumid"),
            ("musicbrainz_releasegroupid", "musicbrainz_releasegroupid"),
            ("musicbrainz_artistid", "musicbrainz_artistid"),
            ("musicbrainz_albumartistid", "musicbrainz_albumartistid"),
        ):
            if _column in payload and not str(payload.get(_column) or "").strip():
                file_tags[_tag_name] = ""
        if file_tags:
            from services.metadata.file_write_policy import filter_library_file_tags

            file_tags = filter_library_file_tags(file_tags)
        if file_tags:
            # ``force=True``: an explicit album-metadata save is AUTHORITATIVE
            # for the fields it submits. With ``tagging.fill_missing_only`` a
            # populated DATE / MUSICBRAINZ_ALBUMID / ALBUMVERSION frame was
            # never overwritten, so Navidrome kept re-indexing the OLD release
            # identity and the next import wrote it straight back (the reported
            # "album keeps re-importing / reverts after a Navidrome import").
            return bool(hooks.update_file_tags(resolved, file_tags, force=True)), resolved
    except Exception as tag_err:
        logger.debug("File tag write failed", track_id=track_id, error=str(tag_err))
    return False, resolved


def _write_album_track_files_bounded(
    jobs: list[tuple[Any, dict, dict, bool]],
    *,
    hooks: AlbumFilePhaseHooks | None = None,
    writer: Callable[..., tuple[bool, str]] | None = None,
) -> list[tuple[bool, str]]:
    """Run one album save's per-track FILE writes, bounded. SYNC.

    Each job is ``(track_id, track, payload, strip_disc_numbers)`` — the exact
    arguments of ``write_track_tags``, which does the actual write.

    ⚠️ WHY THIS EXISTS. The save used to write each file inside its per-track
    loop, so an album cost N SEQUENTIAL disk passes (each one reads the file
    twice to honour ``preserve_file_timestamps`` and then rewrites it). The loop
    was the wall clock behind the reported **Cloudflare 524** — an album save
    that took longer than Cloudflare's 100s origin timeout. Tracks are
    independent files and every write is an atomic temp+replace, so they can run
    together; the pool bounds how many hit one disk at once.

    ⚠️ SYNC ON PURPOSE, and it is the ONE implementation of this phase. It is
    called from a worker thread inline (``asyncio.to_thread``) and directly from
    the background service's own thread, so a small album and a large one go
    through exactly the same code — same cap, same ordering, same crash
    isolation. An ``async`` version would have forced the background path to spin
    up a nested event loop to reach it.

    Returns one ``(ok, file_path)`` per job, IN ORDER, so the caller's failure
    counter still attributes the right file to the right track. One track
    blowing up must not cost the rest of the album its tags.

    ⚠️ ``writer`` is the CALLER's per-file writer when supplied. The default is
    THIS module's ``_write_album_track_file_tags``, resolved at call time, so
    ``monkeypatch.setattr(album_save_file_phase, "_write_album_track_file_tags",
    …)`` intercepts every write this pool makes. The route no longer wraps the
    phase: it hands in its tag-writer PRIMITIVES through the ``hooks`` instead.
    """
    if not jobs:
        return []

    hooks = hooks or AlbumFilePhaseHooks()
    write_one = writer or _write_album_track_file_tags
    # A caller-supplied writer may be a test double with the pre-hooks
    # signature; detect it ONCE instead of retrying a TypeError minted by the
    # write itself (which would write the file twice).
    pass_hooks = _accepts_keyword(write_one, "hooks")

    def _one(job: tuple[Any, dict, dict, bool]) -> tuple[bool, str]:
        track_id, track, payload, strip_disc_numbers = job
        try:
            # ``strip_disc_numbers`` is KEYWORD-ONLY on the phase, so it cannot
            # ride along in an ``*job`` splat.
            if pass_hooks:
                return write_one(
                    track_id, track, payload,
                    strip_disc_numbers=strip_disc_numbers,
                    hooks=hooks,
                )
            return write_one(
                track_id, track, payload,
                strip_disc_numbers=strip_disc_numbers,
            )
        except Exception as exc:  # defensive: keep the other tracks going
            logger.warning(
                "File tag write CRASHED",
                track_id=track_id, error=str(exc),
            )
            return (False, "")

    # ``ThreadPoolExecutor.map`` preserves INPUT order, which the caller depends
    # on to attribute a failure to its own file.
    with ThreadPoolExecutor(max_workers=_FILE_WRITE_CONCURRENCY) as pool:
        return list(pool.map(_one, jobs))


def _resolve_album_cover_bytes(
    cover_url: str,
    album_mbid: str,
    album_rg_mbid: str,
) -> tuple[bytes | None, str]:
    """Fetch the image bytes for an album save — BLOCKING, call via a thread.

    Handles the three shapes the album page can submit: an inline ``data:``
    URL, a plain HTTP(S) URL (the reported gap: a URL-set cover never reached
    the album art or the audio files), or neither — in which case the Cover Art
    Archive is asked for the release MBID (then the release group).

    Returns ``(bytes, mime_type)``; ``bytes`` is ``None`` when nothing could
    be resolved, and failures are logged rather than raised so a bad URL can
    never fail the save.
    """
    if str(cover_url).startswith("data:"):
        import base64 as _b64

        header, _, b64p = cover_url.partition(",")
        mime = header[5:].split(";")[0] or _DEFAULT_COVER_MIME
        try:
            return _b64.b64decode(b64p), mime
        except Exception:
            return None, _DEFAULT_COVER_MIME

    if str(cover_url).startswith("http"):
        import httpx as _httpx

        try:
            resp = _httpx.get(cover_url, timeout=10)
            if resp.status_code == 200 and resp.content:
                return resp.content, (
                    resp.headers.get("content-type") or _DEFAULT_COVER_MIME
                )
        except Exception as exc:
            logger.debug("Album cover URL download failed", url=cover_url, error=str(exc))
        return None, _DEFAULT_COVER_MIME

    if album_mbid:
        # Prefer the Cover Art Archive via the release MBID.
        from api_clients.coverartarchive import (
            get_release_front_image_bytes,
            get_release_group_front_image_bytes,
        )

        try:
            image = get_release_front_image_bytes(album_mbid, size="500")
            if image is None and album_rg_mbid:
                image = get_release_group_front_image_bytes(album_rg_mbid, size="500")
            if image:
                return image, _DEFAULT_COVER_MIME
        except Exception as exc:
            logger.debug("Cover Art Archive fetch failed", release_mbid=album_mbid, error=str(exc))
    return None, _DEFAULT_COVER_MIME


def _run_album_file_sync_phases(
    payload: dict[str, Any],
    *,
    hooks: AlbumFilePhaseHooks | None = None,
    write_files: Callable[[list], list[tuple[bool, str]]] | None = None,
) -> dict[str, Any]:
    """The album save's DISK phase: file tags → cover art → Navidrome rescan.

    SYNC, and the ONE implementation of this phase. It is reached two ways:

    * **inline**, through ``asyncio.to_thread``, for an album small enough that
      the request comfortably fits inside Cloudflare's 100s origin window;
    * **in the background**, on the album-file-sync service's own thread, for an
      album large enough that it does not (the reported 524).

    Keeping one implementation is what makes the background path trustworthy: the
    tag-write policy gates, the concurrency cap and the crash isolation are the
    same code the inline path has always run.

    ``payload`` carries plain data only — the job outlives the request that
    created it, so it can hold no request or session objects.

    ⚠️ THE RESCAN IS THE LAST STEP, AFTER THE TAGS AND THE COVER. Navidrome serves
    its own database and only refreshes when it re-scans; a rescan that ran before
    the files were written would import the PRE-save values and the next import
    would put the old metadata back. Backgrounding the writes without moving the
    rescan would have introduced exactly that bug.

    ⚠️ ``write_files`` is the CALLER's bounded pool when supplied; the default is
    THIS module's ``_write_album_track_files_bounded``, resolved at call time, so
    a patch on this module's name still intercepts the writes.
    """
    jobs = payload.get("file_jobs") or []
    _tags_started = time.monotonic()
    run_writes = write_files or _write_album_track_files_bounded
    if hooks is not None and _accepts_keyword(run_writes, "hooks"):
        results = run_writes(jobs, hooks=hooks)
    else:
        results = run_writes(jobs)
    tags_ms = (time.monotonic() - _tags_started) * 1000.0

    file_failures = 0
    # Reported per file for BOTH paths. A backgrounded save used to be the case
    # where this diagnostic disappeared, because the response had already gone.
    for job, (ok, resolved_file) in zip(jobs, results):
        if not ok:
            file_failures += 1
            logger.warning(
                "File tag write SKIPPED - DB updated only",
                track_id=job[0], file_path=resolved_file,
            )

    cover_embedded = 0
    cover_bytes = payload.get("cover_bytes")
    _cover_started = time.monotonic()
    from services.metadata.file_write_policy import library_field_write_enabled

    if cover_bytes and library_field_write_enabled("cover_art"):
        try:
            from services.enrichment.album_art_service import (
                apply_album_art_to_tracks,
            )

            cover_embedded = apply_album_art_to_tracks(
                str(payload.get("album_artist") or ""),
                str(payload.get("album") or ""),
                cover_bytes,
                str(payload.get("cover_mime") or _DEFAULT_COVER_MIME),
            ) or 0
        except Exception as _cover_exc:
            logger.debug("Album save cover embed failed", error=str(_cover_exc))
    cover_ms = (time.monotonic() - _cover_started) * 1000.0

    rescanned = False
    if payload.get("should_rescan"):
        try:
            from services.scanning.navidrome_rescan_service import request_rescan

            rescanned = bool(request_rescan("album metadata save"))
        except Exception as _rescan_exc:
            logger.debug(
                "Post-save Navidrome rescan request failed", error=str(_rescan_exc)
            )

    # ⭐ The save is DONE, so the album page must stop saying "pending".
    #
    # ``metadata_dirty_for_navidrome`` means "a local correction an import has
    # not confirmed yet". It is set before the DB write so a stale import can
    # never reverse the save, but the page rendered it as "pending" forever:
    # nothing cleared it short of a full Navidrome import. Once the files hold
    # the saved values and a rescan has been requested, there is no local work
    # left; the import's freshness gate still forces/obeys a scan after the
    # write before reading Navidrome (``latest_local_tag_write_epoch``), so
    # clearing the flag here does not reopen the stale-import hole.
    # Clear the pending flag for the files that ACTUALLY hold the saved values.
    # A single unreadable/locked file must not leave the other 99 rows showing
    # "pending" forever, and the rescan REQUEST succeeding is not the proof the
    # files were written — the per-file result is. Failed files stay pending so
    # the page still reports the work that is genuinely outstanding.
    written_track_ids = [
        job[0]
        for job, (ok, _resolved) in zip(jobs, results)
        if ok and job and job[0] is not None
    ]
    if written_track_ids:
        try:
            from services.scanning.reconciliation import (
                confirm_local_writes,
            )

            confirm_local_writes(written_track_ids)
        except Exception as _confirm_exc:
            logger.debug(
                "Post-save pending-clear failed", error=str(_confirm_exc)
            )

    return {
        "file_failures": file_failures,
        "cover_embedded": cover_embedded,
        "rescanned": rescanned,
        "tracks": len(jobs),
        # ⚠️ PER-STEP timings, and they are the point rather than a nicety.
        # "file_tags_ms" used to be the WHOLE disk phase, so a report of "the
        # save is slow" could not say WHICH pass was slow — and the two passes
        # fail for completely different reasons (tag writes scale with the
        # track count, the cover embed scales with file SIZE and runs on a
        # second full rewrite of every file). The two are now separately
        # bounded and separately measured, so the next report names one.
        "tags_ms": round(tags_ms, 1),
        "cover_ms": round(cover_ms, 1),
    }


@dataclass(frozen=True)
class AlbumFilePhaseHooks:
    """Callables the ROUTE owns, so its module-level patches are honoured.

    ⚠️ WHY THESE ARE INJECTED rather than imported at the call site. The
    album-page tests patch ``routes.ui_routes.update_file_tags`` /
    ``resolve_music_file_path`` / ``build_tag_updates`` (the tag writer's
    primitives); a hard import here would make those patches silently
    ineffective. The defaults are the production implementations, so the phase is
    usable — and testable — without a route.

    Everything ELSE in this phase (the per-file writer, the bounded pool, the
    runner, the cover fetch) deliberately defaults to THIS module's names rather
    than being injected: the route no longer wraps them, so a test retargets to
    ``services.albums.album_save_file_phase`` and patches the name here.
    """

    resolve_music_file_path: Callable[[Any], str | None] = resolve_music_file_path
    build_tag_updates: Callable[[dict[str, Any]], dict[str, Any]] = build_tag_updates
    update_file_tags: Callable[..., bool] = update_file_tags
    #: The UI module's own runner, so the module-level seams it exposes (and the
    #: background job's ``payload["runner"]``) stay the ones actually called.
    run_sync_phases: Callable[[dict[str, Any]], dict[str, Any]] = (
        _run_album_file_sync_phases
    )
    #: Blocking cover fetch — resolved here, awaited in a thread by the phase.
    resolve_cover_bytes: Callable[[str, str, str], tuple[bytes | None, str]] = (
        _resolve_album_cover_bytes
    )
    #: Read on every save; injected so a test can flip the threshold.
    album_save_background_config: Callable[[], dict[str, Any]] = (
        get_album_save_background_config
    )


@dataclass
class AlbumFilePhaseContext:
    """Everything the file/cover/disk phase needs, resolved by the route.

    Data only: no request, no form, no session. The file jobs are what the
    DATABASE phase collected — this phase performs the writes, it never decides
    what they are.
    """

    #: ``(track_id, track_row, payload, strip_disc_numbers)`` per track.
    file_jobs: list[tuple[Any, dict[str, Any], dict[str, Any], bool]] = field(
        default_factory=list
    )
    #: The album's names AS SAVED — the ``album_art`` row is keyed by these.
    artist_name: str = ""
    album_name: str = ""
    #: The album's names AFTER the save (a rename is in flight) — the cover
    #: embed looks its rows up by name, so it must use the new ones.
    target_artist: str = ""
    target_album: str = ""
    #: The cover inputs the form carried (an empty URL means "nothing to do").
    cover_url: str = ""
    album_mbid: str = ""
    album_rg_mbid: str = ""
    #: The DATABASE half's counters. Only they can answer "did anything change
    #: that Navidrome would need to re-read?" — a backgrounded job cannot see
    #: them, which is why the answer is computed here and carried in the payload.
    updated_count: int = 0
    reverted_live_count: int = 0
    #: ``time.monotonic()`` at the start of the request, so the inline disk
    #: budget is what is LEFT of the save's total rather than a fresh 45s.
    save_started: float | None = None


@dataclass
class AlbumFilePhaseResult:
    """What the file/cover/disk phase reports back to the route.

    The route turns these into flashes; it does no disk work of its own.
    """

    #: Files the phase was asked to write (``len(file_jobs)``).
    tracks: int = 0
    #: Writes that were refused or crashed — the "DB updated, file NOT" flash.
    file_failures: int = 0
    #: Files whose tags this REQUEST confirmed. 0 when the writes were queued for
    #: the background service or abandoned at the budget: the response must not
    #: claim them.
    tags_written: int = 0
    #: True when the inline disk phase ran to completion (nothing queued, no
    #: abandonment) — the only state in which the file writes are confirmed.
    file_synced: bool = False
    #: The writes were handed to the album-file-sync service (a DECISION).
    backgrounded: bool = False
    #: The inline disk phase hit its budget and the response stopped waiting (an
    #: OUTCOME — the worker thread keeps writing).
    abandoned: bool = False
    #: What actually happened to the disk half, in one unambiguous word.
    #:   COMPLETE                — every tag write finished and was confirmed
    #:   BACKGROUND_QUEUED       — handed to the file-sync service (will run)
    #:   CONTINUES_IN_BACKGROUND — inline budget expired; the worker thread is
    #:                             still writing and the boot reconciler repairs
    #:                             anything it did not finish
    disk_status: str = "COMPLETE"
    #: The cover image bytes were resolved (form URL, HTTP or Cover Art Archive).
    cover_resolved: bool = False
    #: The ``album_art`` row was written in this request — what makes the new art
    #: visible on the page even when the embed is backgrounded.
    cover_stored: bool = False
    #: Files the cover was embedded into (0 when there was nothing to embed).
    cover_embedded: int = 0
    #: The album file sync asked Navidrome to re-scan (disk phase's last step).
    rescanned: bool = False
    #: Whether the disk phase was ASKED to rescan — derived from the DB counters.
    should_rescan: bool = False
    #: The budget the inline phase ran under, for the phase log.
    disk_budget_seconds: float = 0.0
    #: ⚠️ TIMING SEMANTICS. These are measured HERE, around this phase only:
    #: ``file_write_ms`` is the whole inline disk phase's wall time (0 when it
    #: never ran — backgrounded or abandoned), and ``tags_ms`` / ``cover_ms``
    #: are its two passes. They do NOT include the MusicBrainz backfill or the
    #: database phase; the save's ``total_ms`` (which starts at COORDINATOR
    #: ENTRY) and its ``write_loop_ms`` (the database phase alone) are documented
    #: on ``AlbumSaveOutcome`` in ``services/albums/album_save_coordinator.py``.
    file_write_ms: float = 0.0
    #: The two passes, timed separately — "the save is slow" must name one.
    tags_ms: float = 0.0
    cover_ms: float = 0.0


async def _resolve_and_store_cover(
    context: AlbumFilePhaseContext,
    hooks: AlbumFilePhaseHooks,
    result: AlbumFilePhaseResult,
) -> tuple[bytes | None, str]:
    """Fetch the cover and STORE it, or return "no new art".

    ⚠️ The download + the ``album_art`` row stay in the request even when the
    disk phase is backgrounded. They are what makes the new art VISIBLE on the
    album page, and one HTTP fetch plus one small insert is nothing next to the
    N file writes that follow. Only the EMBED (a pass over every audio file)
    moves with the rest of the disk phase.

    ⚠️ THE TRIGGER IS UNCHANGED — still only when the form carries a cover URL.
    Widening it to "or we have an MBID" would ADD a Cover Art Archive fetch to
    every ordinary save that has an MBID, which is the opposite of what this fix
    is for. The lookup fills ``#cover_art_url`` (see ``applyAlbumMatch``), so a
    lookup-then-save already arrives with one.
    """
    if not context.cover_url:
        return None, _DEFAULT_COVER_MIME
    try:
        from services.enrichment.album_art_service import (
            save_album_art_to_db,
        )
        # Blocking (an HTTP fetch, or the Cover Art Archive) — run it in
        # a thread so a slow image host cannot stall the worker, AND
        # under a deadline so it cannot stall the SAVE. Off the event
        # loop is not the same as bounded: the CAA resolver follows
        # redirects (a fresh timeout per hop) and falls back from the
        # release to the release group, so without this the sequence had
        # no ceiling at all.
        cover_bytes, cover_mime = await asyncio.wait_for(
            asyncio.to_thread(
                hooks.resolve_cover_bytes,
                context.cover_url, context.album_mbid, context.album_rg_mbid,
            ),
            timeout=_COVER_FETCH_DEADLINE_SECONDS,
        )
        if cover_bytes:
            await asyncio.to_thread(
                save_album_art_to_db,
                context.artist_name, context.album_name, cover_bytes,
                source="url", mime_type=cover_mime,
            )
            result.cover_stored = True
        result.cover_resolved = bool(cover_bytes)
        return cover_bytes, cover_mime
    except (asyncio.TimeoutError, TimeoutError):
        logger.warning(
            "Album save: cover fetch hit its deadline — saving without new art",
            artist=context.artist_name, album=context.album_name,
            deadline_seconds=_COVER_FETCH_DEADLINE_SECONDS,
        )
        return None, _DEFAULT_COVER_MIME
    except Exception as _cover_exc:
        logger.debug(
            "Album save cover art fetch failed",
            artist=context.artist_name, album=context.album_name,
            error=str(_cover_exc),
        )
        return None, _DEFAULT_COVER_MIME


async def run_album_file_phase(
    context: AlbumFilePhaseContext,
    hooks: AlbumFilePhaseHooks | None = None,
) -> AlbumFilePhaseResult:
    """Run the album save's cover + file/disk phase for ``context``.

    One payload, one runner, two ways to reach it: past a configured track count
    the writes are handed to the background service and the response goes back
    immediately (the reported 524); otherwise they run here, in a worker thread,
    under the budget that is left of the save's total.
    """
    hooks = hooks or AlbumFilePhaseHooks()
    result = AlbumFilePhaseResult(tracks=len(context.file_jobs))

    # ── Phase 3: cover art — fetch and STORE (both paths) ────────────────
    cover_bytes, cover_mime = await _resolve_and_store_cover(context, hooks, result)

    # ── Phase 4: the DISK phase — inline, or in the background ───────────
    # ⚠️ Decided HERE, from values only the database half knows. The
    # background path has no access to ``updated_count`` /
    # ``reverted_live_count`` / whether art was fetched, so it could not work
    # this out for itself.
    #
    # ⚠️ ``genre_only_writes`` is deliberately NOT part of this: genres
    # are database-only now, so a genres-only save changes no file and
    # there would be nothing for Navidrome to re-read.
    result.should_rescan = bool(
        context.updated_count > 0 or context.reverted_live_count > 0 or cover_bytes
    )

    file_payload: dict[str, Any] = {
        # The runner CARRIES these hooks (see ``_runner_carrying``): both the
        # inline path below and the background service call it with the payload
        # alone, and the inner per-file write must keep the caller's primitives.
        "runner": _runner_carrying(hooks),
        "file_jobs": context.file_jobs,
        # The TARGET names — the album may be being renamed, and the cover
        # embed looks its rows up by name.
        "album_artist": context.target_artist,
        "album": context.target_album,
        "cover_bytes": cover_bytes,
        "cover_mime": cover_mime,
        "should_rescan": result.should_rescan,
    }

    _file_started = time.monotonic()
    try:
        _bg_cfg = hooks.album_save_background_config()
    except Exception:
        _bg_cfg = {"enabled": False, "track_threshold": 0}

    if _bg_cfg.get("enabled") and len(context.file_jobs) >= int(
        _bg_cfg.get("track_threshold") or 0
    ):
        try:
            from services.metadata.album_file_sync_service import (
                enqueue_album_file_sync,
            )

            enqueue_album_file_sync(
                artist=context.target_artist,
                album=context.target_album,
                payload=file_payload,
                reason=f"album save ({len(context.file_jobs)} tracks)",
            )
            result.backgrounded = True
            result.disk_status = "BACKGROUND_QUEUED"
        except Exception as _bg_exc:
            # Falling back to INLINE is the safe direction: the database half
            # is already durable, and doing the disk work here is exactly what
            # the user asked for — it just risks the timeout it always did.
            logger.warning(
                "Album file sync could not be queued — running it inline",
                artist=context.artist_name, album=context.album_name,
                error=str(_bg_exc),
            )
            result.backgrounded = False

    if not result.backgrounded:
        # ⚠️ THE INLINE PHASE IS BOUNDED TOO, AND THAT IS NOT REDUNDANT.
        #
        # The tag writes and the cover embed are each concurrent now, which
        # brings a normal album well inside the budget. But this phase's cost
        # is set by the USER'S STORAGE, not by anything this code decides:
        # the same album is ~370ms a file on a local disk and seconds a file
        # on a network mount. No per-phase constant can be tuned to be both
        # safe and useful across that range.
        #
        # So the budget is measured against the only deadline that actually
        # exists — Cloudflare's 100s origin timeout. Expiry abandons the
        # AWAIT, not the work: the worker thread keeps writing and lands
        # every tag it was given. The response just stops claiming to have
        # confirmed them, which is what ``abandoned`` records.
        # Budget = what is LEFT of the total, not a fixed 45s on top of
        # whatever the earlier phases already spent.
        result.disk_budget_seconds = inline_disk_budget(context.save_started)
        try:
            _disk = await asyncio.wait_for(
                asyncio.to_thread(file_payload["runner"], file_payload),
                timeout=result.disk_budget_seconds,
            )
        except (asyncio.TimeoutError, TimeoutError):
            _disk = {}
            result.abandoned = True
            result.disk_status = "CONTINUES_IN_BACKGROUND"
            logger.warning(
                "Album save: file tagging exceeded its inline budget — "
                "responding now, the writes continue in the background",
                artist=context.artist_name, album=context.album_name,
                tracks=len(context.file_jobs),
                budget_seconds=round(result.disk_budget_seconds, 1),
            )
            log_unified(
                f"⏱ Album save: {len(context.file_jobs)} file(s) still being tagged "
                f"after {result.disk_budget_seconds:.0f}s — the database is "
                f"saved and the files are being written in the background"
            )
        # ``_disk`` is EMPTIED on expiry, so the counters below stay 0: reading
        # failures off an abandoned result would report "0 tracks failed" as
        # though that had been checked.
        result.file_failures = int(_disk.get("file_failures") or 0)
        result.cover_embedded = int(_disk.get("cover_embedded") or 0)
        result.rescanned = bool(_disk.get("rescanned"))
        result.tags_ms = float(_disk.get("tags_ms") or 0.0)
        result.cover_ms = float(_disk.get("cover_ms") or 0.0)
        result.file_synced = not result.abandoned
        result.tags_written = (
            max(0, result.tracks - result.file_failures)
            if result.file_synced
            else 0
        )
    result.file_write_ms = (time.monotonic() - _file_started) * 1000.0
    return result


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
# The phase's entry points, under names a route or a test can import without
# reaching into the module's private casing. They ARE the implementations above
# (not wrappers), so the source and behaviour of each phase stay single.
write_album_track_file_tags = _write_album_track_file_tags
write_album_track_files_bounded = _write_album_track_files_bounded
run_album_file_sync_phases = _run_album_file_sync_phases
resolve_album_cover_bytes = _resolve_album_cover_bytes

#: The phase's tuning, under public names for the route and its timeout tests.
FILE_GENRE_TAG_FIELDS = _FILE_GENRE_TAG_FIELDS
FILE_WRITE_CONCURRENCY = _FILE_WRITE_CONCURRENCY
COVER_FETCH_DEADLINE_SECONDS = _COVER_FETCH_DEADLINE_SECONDS
INLINE_DISK_BUDGET_SECONDS = _INLINE_DISK_BUDGET_SECONDS
INLINE_DISK_MIN_SECONDS = _INLINE_DISK_MIN_SECONDS
SAVE_TOTAL_BUDGET_SECONDS = _SAVE_TOTAL_BUDGET_SECONDS

__all__ = [
    "AlbumFilePhaseContext",
    "AlbumFilePhaseHooks",
    "AlbumFilePhaseResult",
    "COVER_FETCH_DEADLINE_SECONDS",
    "FILE_GENRE_TAG_FIELDS",
    "FILE_WRITE_CONCURRENCY",
    "INLINE_DISK_BUDGET_SECONDS",
    "INLINE_DISK_MIN_SECONDS",
    "SAVE_TOTAL_BUDGET_SECONDS",
    "inline_disk_budget",
    "resolve_album_cover_bytes",
    "run_album_file_phase",
    "run_album_file_sync_phases",
    "write_album_track_file_tags",
    "write_album_track_files_bounded",
]

"""The album save's ORCHESTRATION: MB backfill → DB phase → file phase.

WHY THIS MODULE EXISTS
---------------------
``routes/ui_routes.album_detail`` is a page route, not a save coordinator. Its
POST branch had already handed the form parsing to ``album_save_contract``, the
database phase to ``album_save_service`` and the file/cover/disk phase to
``album_save_file_phase``; what was still inline was the ORDER those run in and
the deadline each one is given:

  1. resolve the MusicBrainz backfill (bounded, OFF the event loop);
  2. run the DATABASE phase in a worker thread, bounded by what is left of the
     save's total budget;
  3. hand the database half's counters to the FILE / COVER / DISK phase, which
     owns its own inline budget;
  4. write the one phase-timing line that says where the save spent its time.

None of that reads the request, a flash or a redirect — it is orchestration, so
it lives here and the route is left with: parse → context → :meth:`save` →
request-scoped flashes + redirect.

THE BOUNDARY
------------
* :class:`~services.albums.album_save_service.AlbumSaveContext` is the whole
  INPUT. It already carries the tracks, the parsed form, every resolved value and
  the presence flags, so the backfill query, the database budget and the file
  phase's context are all derivable from it — the coordinator needs no request.
* :class:`AlbumSaveOutcome` is the whole OUTPUT: the database phase's result, the
  file phase's result, the MusicBrainz values that were merged, and the timings
  the phase log reports.
* :class:`AlbumSaveCoordinatorHooks` carries the callables the ROUTE owns, so the
  module-level patches on ``routes.ui_routes`` still reach them (the same
  monkeypatch seam the two phases already use).

``AlbumSaveOutcome.db_abandoned`` is the ONE outcome the route must branch on:
the database phase ran out of budget, so the response says so and does NOT fall
through to flashes that would claim a completed save. Everything request-scoped —
the flash texts, their order, the redirect scope — stays in the route.

TIMING SEMANTICS (read this before comparing the phase log's numbers)
--------------------------------------------------------------------
* ``total_ms`` starts at COORDINATOR ENTRY (the ``time.monotonic()`` taken at
  the top of :meth:`AlbumSaveCoordinator.save`), not at the start of the HTTP
  request. It therefore covers the MusicBrainz backfill, the DATABASE phase and
  the FILE/COVER/DISK phase — and nothing the route did before handing over
  (form parsing, the track load) or after it returns (flashes, redirect).
* ``write_loop_ms`` covers the DATABASE PHASE ALONE: it is measured from just
  before ``run_db_phase`` is dispatched and stopped as soon as it returns (or
  is abandoned). It is NOT "the write loop plus the file writes", and it does
  not include the backfill that preceded it — that is ``mb_backfill_ms``.
* The file phase is timed separately, in
  ``services/albums/album_save_file_phase.py``: ``file_tags_ms`` is the inline
  disk phase's wall time (0 when it was backgrounded or abandoned),
  ``tag_writes_ms`` / ``cover_embed_ms`` are its two passes.
* ``total_ms`` is an upper bound on the sum of the parts, not an equality: it
  also holds the uncovered gaps (the phase-log construction itself) and, when
  the disk phase is abandoned, the time spent waiting for the budget to expire.

⚠️ THIS IS A MOVE, NOT A REWRITE. The order (backfill → DB → file), both
deadlines, the backgrounding decision, every log line and the exact values
handed to each phase are the behaviour ``album_detail`` had. Every comment
explaining a bug came with the code.

REMAINING COUPLING (deliberate)
-------------------------------
* The route still resolves the ``AlbumSaveContext`` from the form (parse →
  context), builds the two phases' hooks from ITS module-level names, and does
  the flashes/redirect. Those are request-scoped by definition.
* The route still clears the stashed "Lookup MBID" recommendations
  (``discard_album_recommendations``) after the save: it is gated on a form field
  (``pending_recommendations``) the coordinator never sees, and it must not run
  for a save that abandoned its database phase.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field, replace
from typing import Any, Awaitable, Callable

import structlog

from helpers.logging_config import log_unified
from services.albums.album_save_file_phase import (
    SAVE_TOTAL_BUDGET_SECONDS,
    AlbumFilePhaseContext,
    AlbumFilePhaseHooks,
    AlbumFilePhaseResult,
    run_album_file_phase,
)
from services.albums.album_save_service import (
    AlbumSaveContext,
    AlbumSaveHooks,
    AlbumSaveResult,
    run_album_db_phase,
)

logger = structlog.get_logger(__name__)


#: How long an album save may wait for the MusicBrainz enrichment.
#:
#: The backfill runs two calls through the SHARED MusicBrainz client, whose
#: throttle sleeps to claim a slot in a 1 req/s budget a running scan also
#: spends (production has seen 30-40s calls). Cloudflare ends an unanswered
#: origin request after 100s (error 524 — the reported "timeout when saving"),
#: so the enrichment is given a deadline and the save continues with the values
#: the form already carries: those fields are additive, and a later save or scan
#: fills anything a deadline dropped.
MB_BACKFILL_DEADLINE_SECONDS = 15.0

#: Floor for the database half. It is synchronous work in a worker thread (one
#: bulk payload build + one bulk upsert), but a large album against a slow or
#: recovering database can still outlive the origin timeout. Bounding the AWAIT
#: does not stop the thread — it commits on its own — but it keeps the response
#: under Cloudflare's 100s line instead of being cut off with nothing returned.
DB_PHASE_MIN_SECONDS = 10.0


def _enqueue_file_sync_after_abandon(
    db_result: AlbumSaveResult,
    context: AlbumSaveContext,
    hooks: AlbumSaveCoordinatorHooks,
) -> None:
    """Finish an ABANDONED save's disk half in the background.

    ⚠️ WHY THIS EXISTS. The database phase marks each saved row
    ``metadata_dirty_for_navidrome`` (so a stale Navidrome import cannot revert
    the correction). The pending badge is cleared only by the DISK phase, which
    calls ``confirm_local_writes`` for every file it actually writes. When the
    database phase exceeds its budget the coordinator returns BEFORE the disk
    phase, so nothing ever clears those flags: every track stayed "pending"
    forever after a completed save (reported for a 99-track album). The response
    could not wait for the database, but the disk half can still run once it
    commits — this queues it so the tags land AND the badge clears.
    """
    jobs = list(getattr(db_result, "file_jobs", None) or [])
    if not jobs:
        # Nothing was queued for a file write, so there is no pending file work
        # to complete. (The database rows themselves are already committed.)
        return
    # ⚠️ A FAILED database write never marked anything dirty (the bulk writer is
    # all-or-nothing), so writing its file payloads now would put tags on disk
    # that the database does not hold. Leave the files alone.
    if int(getattr(db_result, "db_failures", 0) or 0) > 0:
        logger.warning(
            "Abandoned album save: database phase reported failures — "
            "not writing file tags",
            artist=context.artist_name, album=context.album_name,
            db_failures=int(getattr(db_result, "db_failures", 0) or 0),
        )
        return
    try:
        from services.metadata.album_file_sync_service import (
            enqueue_album_file_sync,
        )
        from services.albums.album_save_file_phase import _runner_carrying

        file_hooks = hooks.file_hooks or AlbumFilePhaseHooks()
        artist = context.new_artist or context.artist_name
        album = context.new_title or context.album_name
        payload = {
            "runner": _runner_carrying(file_hooks),
            "file_jobs": jobs,
            # Target names: the album may be mid-rename.
            "album_artist": artist,
            "album": album,
            # The cover phase never ran on this path; the cover is additive and
            # a later save/scan fills it. The tags are what the badge waits on.
            "cover_bytes": None,
            "cover_mime": "image/jpeg",
            "should_rescan": bool(
                getattr(db_result, "updated_count", 0)
                or getattr(db_result, "reverted_live_count", 0)
            ),
        }
        enqueue_album_file_sync(
            artist=artist,
            album=album,
            payload=payload,
            reason="abandoned album save",
        )
        log_unified(
            f"⏱ Album save: database phase finished late for {album} — queued "
            f"{len(jobs)} file write(s) in the background so the pending badge clears"
        )
    except Exception as exc:
        logger.warning(
            "Abandoned album save: background file sync could not be queued",
            artist=context.artist_name, album=context.album_name, error=str(exc),
        )


def fetch_album_mb_backfill(
    album_mbid: str,
    album_type: str,
    release_values: dict[str, str],
) -> dict[str, Any]:
    """MusicBrainz backfill for one album save — BLOCKING, call via a thread.

    Returns the album-level values to merge (each only filled when the caller
    passed nothing) plus the per-recording track map
    (``recording_mbid -> {writer, is_cover, original_cover_artist,
    musicbrainz_genres, work_mbid}``).

    ⚠️ This runs two calls through the shared MusicBrainz client, whose
    ``_strict_throttle`` SLEEPS to reserve a slot in a 1 req/s budget shared
    with any running scan (the production log shows 30-40s calls). Running it
    inline on ``album_detail``'s event loop is what made saving metadata time
    out and stalled every other request in the same hypercorn worker.

    The route keeps NO same-named seam any more: it hands this function to
    :class:`AlbumSaveCoordinatorHooks` directly, looked up on its own globals at
    call time, so ``monkeypatch.setattr(ui_routes, "fetch_album_mb_backfill", …)``
    and a patch on THIS module's name both intercept the call.
    """
    out: dict[str, Any] = {
        "albumartist_mbid": "",
        "albumtype": album_type,
        "albumstatus": release_values.get("releasestatus") or "",
        "releasecountry": release_values.get("releasecountry") or "",
        "originalyear": release_values.get("originalyear") or "",
        "release_group_mbid": "",
        "release_group_disambiguation": "",
        "track_map": {},
    }
    if not album_mbid:
        return out
    try:
        from services.enrichment.musicbrainz_service import (
            fetch_musicbrainz_release_metadata,
            get_shared_mb_client,
        )

        mb_release = fetch_musicbrainz_release_metadata(album_mbid)
        if not mb_release:
            return out
        out["release_group_disambiguation"] = str(
            mb_release.get("release_group_disambiguation") or ""
        ).strip()
        out["release_group_mbid"] = str(
            mb_release.get("release_group_mbid") or ""
        ).strip()

        # Re-fetch the raw release for artist-credit MBIDs (the metadata helper
        # returns display names only).
        raw = get_shared_mb_client().get_release(
            album_mbid, inc="artist-credits+release-groups",
        )
        if raw:
            credit = raw.get("artist-credit") or []
            if credit:
                first = credit[0]
                art = first.get("artist") or {}
                if isinstance(art, dict):
                    out["albumartist_mbid"] = str(art.get("id") or "")
            if not out["albumtype"]:
                out["albumtype"] = (
                    ((raw.get("release-group") or {}).get("primary-type") or "")
                    or album_type
                )
            if not out["release_group_disambiguation"]:
                out["release_group_disambiguation"] = str(
                    ((raw.get("release-group") or {}).get("disambiguation") or "")
                ).strip()
            if not out["albumstatus"]:
                out["albumstatus"] = str(raw.get("status") or "")
            if not out["releasecountry"]:
                out["releasecountry"] = str(raw.get("country") or "")
            if not out["originalyear"]:
                out["originalyear"] = (
                    ((raw.get("release-group") or {}).get("first-release-date") or "")
                )[:4]

        # Per-recording enrichment: writer / cover / genre data per track.
        for mt in (mb_release.get("tracks") or []):
            recording = str(mt.get("recording_mbid") or "").strip()
            if not recording:
                continue
            entry: dict[str, Any] = {}
            if mt.get("writer"):
                entry["writer"] = mt["writer"]
            if mt.get("is_cover"):
                entry["is_cover"] = True
                if mt.get("original_cover_artist"):
                    entry["original_cover_artist"] = mt["original_cover_artist"]
            if mt.get("musicbrainz_genres"):
                entry["musicbrainz_genres"] = mt["musicbrainz_genres"]
            if mt.get("work_mbid"):
                entry["work_mbid"] = mt["work_mbid"]
            if entry:
                out["track_map"][recording] = entry
    except Exception as exc:
        logger.debug("Album MB backfill failed", error=str(exc))
    return out


@dataclass(frozen=True)
class AlbumSaveCoordinatorHooks:
    """Callables the ROUTE owns, so its module-level patches are honoured.

    ⚠️ ``fetch_mb_backfill`` and the two phase runners are PASSED IN for the
    same reason :class:`AlbumSaveHooks` exists: the album-page tests replace
    module-level names on ``routes.ui_routes`` (the tag writer's primitives, the
    bulk writer, the live-state helpers, the backfill and the phase runners),
    and a hard import here would silently defeat ``monkeypatch.setattr``.

    The defaults are the production implementations, so a coordinator is usable —
    and testable — without a route. They are ALSO the names a test can patch
    instead (``services.albums.album_save_coordinator.fetch_album_mb_backfill``
    etc.), which is what the seam-free tests do: the route passes its globals in,
    so either module's binding intercepts.
    """

    fetch_mb_backfill: Callable[
        [str, str, dict[str, str]], dict[str, Any]
    ] = fetch_album_mb_backfill
    run_db_phase: Callable[
        [AlbumSaveContext, AlbumSaveHooks | None], AlbumSaveResult
    ] = run_album_db_phase
    run_file_phase: Callable[..., Awaitable[AlbumFilePhaseResult]] = (
        run_album_file_phase
    )
    #: The two phases' own writer seams (a route builds these from ITS names).
    db_hooks: AlbumSaveHooks | None = None
    file_hooks: AlbumFilePhaseHooks | None = None


@dataclass
class AlbumSaveOutcome:
    """Everything the request needs after one album save.

    The two phase results are carried WHOLE (``db`` / ``file``) rather than
    flattened, so the route's flashes and phase log read exactly the fields they
    read before the move — and a new counter added to a phase needs no change
    here.
    """

    #: The DATABASE phase's counters and file jobs. An EMPTY result when the
    #: phase was abandoned at its deadline (nothing may be read off it).
    db: AlbumSaveResult = field(default_factory=AlbumSaveResult)
    #: The FILE / COVER / DISK phase's outcome. An empty result when the
    #: database phase was abandoned — the file phase never ran.
    file: AlbumFilePhaseResult = field(default_factory=AlbumFilePhaseResult)
    #: The MusicBrainz values that were merged into the database phase.
    mb_albumartist_mbid: str = ""
    mb_albumtype: str = ""
    mb_albumstatus: str = ""
    mb_releasecountry: str = ""
    mb_originalyear: str = ""
    mb_track_map: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: True when the DATABASE phase hit its budget: the worker thread keeps
    #: going, but this request confirmed nothing and must not claim it did.
    db_abandoned: bool = False
    #: Where the time went, in milliseconds, for the phase log.
    #:
    #: ``mb_backfill_ms`` — the MusicBrainz backfill only (0 when the
    #: release-change gate skipped it).
    #: ``write_loop_ms`` — the DATABASE PHASE ALONE, measured from just before
    #: ``run_db_phase`` is dispatched to just after it returns/abandons. It does
    #: NOT include the file writes and it does NOT include the backfill.
    #: ``total_ms`` — the WHOLE save, measured from COORDINATOR ENTRY (the first
    #: ``time.monotonic()`` in ``save()``), so backfill + database + file phase.
    #: It excludes the route's own work before the hand-over (form parsing, the
    #: track load) and after it (flashes, redirect), and it is an UPPER BOUND on
    #: the parts rather than their sum.
    mb_backfill_ms: float = 0.0
    write_loop_ms: float = 0.0
    total_ms: float = 0.0
    #: Rows this page was scoped to (the log's `tracks` field).
    tracks: int = 0


class AlbumSaveCoordinator:
    """Runs an album save: MusicBrainz backfill → database → files."""

    def __init__(self, hooks: AlbumSaveCoordinatorHooks | None = None) -> None:
        self._hooks = hooks or AlbumSaveCoordinatorHooks()

    async def save(self, context: AlbumSaveContext) -> AlbumSaveOutcome:
        """Run the whole save for ``context`` and return its outcome.

        The request-scoped parts stay with the caller: this method never flashes
        and never redirects. It DOES log (the one phase line that says where the
        time went) because that line is about the save, not about the response.
        """
        hooks = self._hooks
        outcome = AlbumSaveOutcome(tracks=len(context.tracks))

        # ⚠️ MEASURED FROM HERE. Every phase below is given what is LEFT of the
        # save's total budget; nothing before this point is timed, which is the
        # behaviour the handler had (it started its clock immediately before the
        # backfill).
        _save_started = time.monotonic()

        # ── MusicBrainz album-artist backfill ────────────────────────────
        # The release picker populates ``album_mbid`` (release) + the release
        # group MBID, but NOT the album-artist MBID / release type / status /
        # country — so saving writes only a subset of the MB tags, and tracks
        # that never got MB-enriched stay missing the album-level tags
        # Navidrome needs to merge them into one album.  When a release MBID
        # is present, fetch the release's artist credit and backfill the
        # album-artist MBID (plus other MB album fields) onto EVERY track so
        # the file tags are complete and consistent.
        _mb_albumartist_mbid = ""
        _mb_albumtype = context.album_type
        _mb_albumstatus = context.release_values.get("releasestatus") or ""
        _mb_releasecountry = context.release_values.get("releasecountry") or ""
        _mb_originalyear = context.release_values.get("originalyear") or ""
        _mb_rg_disambiguation: str | None = None
        # recording_mbid → {writer, is_cover, original_cover_artist,
        # musicbrainz_genres, work_mbid} — used to update covers + writers on
        # every track of the album when saving from the release picker.
        _mb_track_map: dict[str, dict[str, Any]] = {}
        # ⚠️ ONLY WHEN THE RELEASE CHANGED — and off the event loop.
        #
        # This backfill belongs to the release picker (the values it fills are
        # the ones a newly-linked release contributes). Re-fetching the SAME
        # release on every ordinary edit costs two MusicBrainz calls whose
        # shared throttle SLEEPS to hold a slot in a 1 req/s budget — tens of
        # seconds while a scan runs. In an ``async`` handler that stalled the
        # whole worker, which is the reported "timeouts when saving metadata".
        #
        # It is ALSO bounded (see ``MB_BACKFILL_DEADLINE_SECONDS``): off the
        # event loop is not the same as off the critical path — a saturated
        # throttle would still hold THIS response past Cloudflare's 100s origin
        # timeout (the reported error 524). ``wait_for`` abandons the await,
        # not the work: the worker thread finishes on its own and its result is
        # dropped, so nothing is left half-written. Losing it costs only the
        # additive enrichment — the form already carries the album-level
        # fields, and a later save or scan fills the rest.
        _prev_rgs = {
            str(
                t.get("musicbrainz_releasegroupid")
                or t.get("musicbrainz_release_group_id")
                or ""
            ).strip()
            for t in context.tracks
        }
        _prev_rg = next((rg for rg in sorted(_prev_rgs) if rg), "")
        _release_group_changed = bool(
            context.album_rg_mbid
            and context.album_rg_mbid.strip() != _prev_rg
        )
        _prev_mbids = {
            str(t.get("musicbrainz_album_mbid") or "").strip()
            for t in context.tracks
        }
        _prev_mbid = next((m for m in sorted(_prev_mbids) if m), "")
        _release_changed = bool(context.album_mbid and context.album_mbid != _prev_mbid)
        _form_disambig = str(context.release_group_disambiguation or "").strip()
        _stored_disambigs = {
            str(t.get("release_group_disambiguation") or "").strip()
            for t in context.tracks
        }
        _stored_disambig = next(
            (value for value in sorted(_stored_disambigs) if value), ""
        )
        _stored_albumversions = {
            str(t.get("albumversion") or "").strip()
            for t in context.tracks
        }
        _stored_albumversion = next(
            (value for value in sorted(_stored_albumversions) if value), ""
        )
        _album_title = str(context.new_title or context.album_name or "").strip()
        _duplicated_base_subtitle = bool(
            _stored_disambig
            and _album_title
            and (
                _stored_disambig.casefold().startswith(
                    f"{_album_title.casefold()} ("
                )
                or _stored_disambig.casefold() == _album_title.casefold()
            )
        )
        _stale_subtitle = bool(
            _stored_disambig
            and _stored_albumversion
            and _stored_disambig.casefold()
            == _stored_albumversion.casefold()
        )
        _albumversion_duplicates_base = bool(
            _stored_albumversion
            and _album_title
            and _stored_albumversion.casefold().startswith(
                f"{_album_title.casefold()} ("
            )
        )
        _disambig_form_posted = (
            "album_release_group_disambiguation" in context.form_fields
        )
        _missing_disambiguation = bool(
            context.album_mbid
            and _disambig_form_posted
            and not _stored_disambig
            and not _form_disambig
            and _stored_albumversion
        )
        _refresh_disambiguation = bool(
            context.album_mbid
            and _disambig_form_posted
            and not _release_changed
            and (
                _missing_disambiguation
                or _duplicated_base_subtitle
                or _stale_subtitle
                or _albumversion_duplicates_base
            )
        )
        _should_backfill = bool(_release_changed or _refresh_disambiguation)
        if _release_group_changed or _release_changed or _refresh_disambiguation:
            _mb_rg_disambiguation = ""
        if _should_backfill:
            _mb_started = time.monotonic()
            try:
                _back = await asyncio.wait_for(
                    asyncio.to_thread(
                        hooks.fetch_mb_backfill,
                        context.album_mbid, _mb_albumtype, context.release_values,
                    ),
                    timeout=MB_BACKFILL_DEADLINE_SECONDS,
                )
            except (asyncio.TimeoutError, TimeoutError):
                logger.warning(
                    "Album save: MusicBrainz backfill hit its deadline — "
                    "saving with the values the form provided",
                    release_mbid=context.album_mbid,
                    deadline_seconds=MB_BACKFILL_DEADLINE_SECONDS,
                )
                _back = {}
            outcome.mb_backfill_ms = (time.monotonic() - _mb_started) * 1000.0
            _mb_albumartist_mbid = _back.get("albumartist_mbid") or _mb_albumartist_mbid
            _mb_albumtype = _back.get("albumtype") or _mb_albumtype
            _mb_albumstatus = _back.get("albumstatus") or _mb_albumstatus
            _mb_releasecountry = _back.get("releasecountry") or _mb_releasecountry
            _mb_originalyear = _back.get("originalyear") or _mb_originalyear
            _mb_track_map = _back.get("track_map") or _mb_track_map
            _form_disambig_changed = bool(
                _form_disambig
                and _form_disambig not in _stored_disambigs
            )
            if "release_group_disambiguation" in _back:
                _mb_rg_disambiguation = str(
                    _back.get("release_group_disambiguation") or ""
                ).strip()
            elif _form_disambig_changed or (not _release_changed and _form_disambig):
                _mb_rg_disambiguation = _form_disambig
            elif _release_changed:
                _mb_rg_disambiguation = ""
            _back_rg = str(_back.get("release_group_mbid") or "").strip()
            if _back_rg and not _release_group_changed and _back_rg != _prev_rg:
                _release_group_changed = True

        outcome.mb_albumartist_mbid = _mb_albumartist_mbid
        outcome.mb_albumtype = _mb_albumtype
        outcome.mb_albumstatus = _mb_albumstatus
        outcome.mb_releasecountry = _mb_releasecountry
        outcome.mb_originalyear = _mb_originalyear
        outcome.mb_track_map = _mb_track_map

        # The resolved values ride INTO the database phase on its own context —
        # as a COPY, so the caller's record still says what the request parsed.
        db_context = replace(
            context,
            mb_albumartist_mbid=_mb_albumartist_mbid,
            mb_albumtype=_mb_albumtype,
            mb_albumstatus=_mb_albumstatus,
            mb_releasecountry=_mb_releasecountry,
            mb_originalyear=_mb_originalyear,
            mb_track_map=_mb_track_map,
            release_group_changed=_release_group_changed,
            release_group_disambiguation_refreshed=_refresh_disambiguation,
            mb_release_group_disambiguation=_mb_rg_disambiguation,
        )

        _write_loop_started = time.monotonic()

        # ── The DATABASE phase ────────────────────────────────────────────
        #
        # ⚠️ IN A WORKER THREAD (timeout fix).
        #
        # Everything the service does — per-track payload build, the batched
        # genre fill, the live-state reverts, the bulk upsert, the album-wide
        # identity fan-out and the lookup-skip write — is SYNCHRONOUS database
        # work. It used to run inline in the ``async`` handler, so a slow
        # database stalled the whole hypercorn worker AND had no deadline: the
        # one unbounded phase of the save, and the remaining cause of the
        # Cloudflare 524. Nothing in it awaits, and every input is plain data by
        # the time it is called.
        #
        # ⚠️ BOUNDED. Running it off the event loop stopped it stalling the
        # worker, but it was still UNBOUNDED: a large album against a slow or
        # recovering database held the response past the proxy timeout. The
        # worker keeps going after this expires (it is one bulk commit); the
        # response just stops waiting and says so.
        _db_budget = max(
            DB_PHASE_MIN_SECONDS,
            SAVE_TOTAL_BUDGET_SECONDS - (time.monotonic() - _save_started),
        )
        # ⚠️ SHIELDED, SO THE WORKER KEEPS RUNNING AFTER THE AWAIT GIVES UP.
        # ``asyncio.wait_for(asyncio.to_thread(...))`` cancelled the wrapper on
        # timeout and threw away the worker's RESULT — so the coordinator could
        # never learn which files still needed writing. With an explicit task
        # plus ``shield``, the worker finishes on its own and its result is
        # handed to a done-callback, which queues the disk half (and therefore
        # clears the pending badge).
        _db_task = asyncio.create_task(
            asyncio.to_thread(hooks.run_db_phase, db_context, hooks.db_hooks)
        )
        try:
            db_result = await asyncio.wait_for(
                asyncio.shield(_db_task), timeout=_db_budget,
            )
        except (asyncio.TimeoutError, TimeoutError):
            logger.warning(
                "Album save: database phase exceeded its budget — the commit "
                "continues in the worker thread",
                artist=context.artist_name,
                album=context.album_name,
                tracks=len(context.tracks),
                budget_seconds=round(_db_budget, 1),
            )
            log_unified(
                f"⏱ Album save: database phase for {len(context.tracks)} track(s) is "
                f"still running after {_db_budget:.0f}s — responding now so the "
                "request does not hit the proxy timeout; the file writes are queued "
                "to run as soon as the commit finishes"
            )

            def _finish_abandoned(_task: asyncio.Future[AlbumSaveResult]) -> None:
                if _task.cancelled():
                    return
                _exc = _task.exception()
                if _exc is not None:
                    logger.warning(
                        "Abandoned album save: database phase failed in the worker",
                        artist=context.artist_name, album=context.album_name,
                        error=str(_exc),
                    )
                    return
                _enqueue_file_sync_after_abandon(
                    _task.result(), context, hooks,
                )

            _db_task.add_done_callback(_finish_abandoned)
            outcome.db = AlbumSaveResult()
            outcome.db_abandoned = True
            outcome.write_loop_ms = (
                time.monotonic() - _write_loop_started
            ) * 1000.0
            outcome.total_ms = (time.monotonic() - _save_started) * 1000.0
            return outcome

        outcome.db = db_result
        # The database half is done — recorded here so the phase log can still
        # separate the DB loop from everything that touches the disk.
        outcome.write_loop_ms = (
            time.monotonic() - _write_loop_started
        ) * 1000.0

        # ── The FILE, COVER and DISK phase ────────────────────────────────
        # ONE call. The download + the ``album_art`` row, the background
        # decision, the per-track tag writes (bounded), the cover embed and the
        # rescan all live in ``services/albums/album_save_file_phase.py``; this
        # coordinator hands over plain data and gets counters back.
        #
        # ⚠️ THE BUDGETS STAY DIFFERENT, AND DELIBERATELY SO. The DATABASE
        # phase's deadline above is a property of the save; the DISK phase's
        # budget is what is LEFT of the same total
        # (``SAVE_TOTAL_BUDGET_SECONDS``), floored and capped inside the service
        # — see ``inline_disk_budget``.
        file_context = AlbumFilePhaseContext(
            file_jobs=db_result.file_jobs,
            # The names AS SAVED key the ``album_art`` row...
            artist_name=context.artist_name,
            album_name=context.album_name,
            # ...while the TARGET names are what the embed looks up.
            target_artist=context.new_artist or context.artist_name,
            target_album=context.new_title or context.album_name,
            cover_url=context.cover_url,
            album_mbid=context.album_mbid,
            album_rg_mbid=context.album_rg_mbid,
            # ⚠️ Decided from values only the DATABASE half knows. The
            # background path has no access to ``updated_count`` /
            # ``reverted_live_count`` / whether art was fetched, so it could not
            # work ``should_rescan`` out for itself.
            updated_count=db_result.updated_count,
            reverted_live_count=db_result.reverted_live_count,
            save_started=_save_started,
        )
        file_result = await hooks.run_file_phase(
            file_context, hooks=hooks.file_hooks,
        )
        outcome.file = file_result

        # ── The phase log ─────────────────────────────────────────────────
        # One line saying WHERE a save spent its time. Every slow phase of this
        # save has produced a timeout report at some point — first the
        # MusicBrainz calls on the event loop, then the wall clock that
        # outlived Cloudflare's 100s origin timeout (error 524) — and without
        # numbers the next one is a guess. ``file_tags_ms`` is the concurrent
        # phase's TOTAL wall time, not the sum of its writes.
        #
        # ⚠️ ALSO SENT TO ``log_unified``, so it lands in the Logs page rather
        # than only in the JSON app log. The last two reports of this timeout
        # arrived without the numbers this line already collected, because the
        # person reading the UI logs could not see them.
        outcome.total_ms = (time.monotonic() - _save_started) * 1000.0
        logger.info(
            "Album save phases",
            artist=context.artist_name,
            album=context.album_name,
            tracks=len(context.tracks),
            updated=db_result.updated_count,
            db_failures=db_result.db_failures,
            file_failures=file_result.file_failures,
            backgrounded=file_result.backgrounded,
            abandoned=file_result.abandoned,
            disk_status=file_result.disk_status,
            mb_backfill_ms=round(outcome.mb_backfill_ms, 1),
            write_loop_ms=round(outcome.write_loop_ms, 1),
            file_tags_ms=round(file_result.file_write_ms, 1),
            tag_writes_ms=round(file_result.tags_ms, 1),
            cover_embed_ms=round(file_result.cover_ms, 1),
            total_ms=round(outcome.total_ms, 1),
        )
        log_unified(
            f"💾 Album save: {context.album_name} — {len(context.tracks)} track(s) in "
            f"{outcome.total_ms / 1000.0:.1f}s "
            f"| MB backfill {outcome.mb_backfill_ms / 1000.0:.1f}s "
            f"| DB {outcome.write_loop_ms / 1000.0:.1f}s "
            f"| tags {file_result.tags_ms / 1000.0:.1f}s "
            f"| cover {file_result.cover_ms / 1000.0:.1f}s"
            + (" | TAGGING CONTINUES IN BACKGROUND" if file_result.abandoned else "")
        )

        return outcome


async def run_album_save(
    context: AlbumSaveContext,
    hooks: AlbumSaveCoordinatorHooks | None = None,
) -> AlbumSaveOutcome:
    """Run the whole album save for ``context``.

    Thin module-level entry point, mirroring ``run_album_db_phase`` /
    ``run_album_file_phase`` so the route has one call to make.
    """
    return await AlbumSaveCoordinator(hooks).save(context)


__all__ = [
    "AlbumSaveCoordinator",
    "AlbumSaveCoordinatorHooks",
    "AlbumSaveOutcome",
    "DB_PHASE_MIN_SECONDS",
    "MB_BACKFILL_DEADLINE_SECONDS",
    "fetch_album_mb_backfill",
    "run_album_save",
]

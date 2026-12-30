"""The album save's DATABASE phase, behind a data-only context boundary.

WHY THIS MODULE EXISTS
----------------------
The album page's POST handler (``routes/ui_routes.album_detail``) used to build
its whole save inline: parse the form, resolve the MusicBrainz backfill, run a
~500-line synchronous database phase inside a nested closure, then write cover
art and file tags. Every slice has moved out since: the form parsing (into
``album_save_contract``), this DATABASE phase, the file/cover/disk phase
(``album_save_file_phase``) and the ORDER plus deadlines that drive them all
(``album_save_coordinator``). The handler is now
parse → context → ``AlbumSaveCoordinator.save()`` → flashes/redirect.

The boundary is deliberately DUMB:

  * :class:`AlbumSaveContext` is a plain data record of everything the phase
    needed from the request (rows, resolved form values, the MB backfill, the
    disc decisions);
  * :class:`AlbumSaveResult` (defined in ``album_save_contract``) carries back
    only the counters and the file jobs the file phase consumes.

Nothing here reads the request, a Flask/Quart form, or a config object, so the
phase can be tested without an app context.

⚠️ THIS IS A MOVE, NOT A REWRITE. Ordering, gating (presence vs truthiness),
logging and the "a refused write must never read as no changes" contract are
byte-for-byte the behaviour ``album_detail`` had. Every comment explaining a bug
came with the code.

REMAINING COUPLING (deliberate, for this slice)
----------------------------------------------
* The route still owns the staged-review WHITELIST (``_STAGED_WRITABLE``) and
  passes it in as ``AlbumSaveContext.staged_writable``.
* The route still owns the form's presence semantics: ``form_fields`` is the set
  of posted names, so "the box was carried but emptied" and "the box was not
  part of this save" remain distinguishable without the service seeing a form.
* ``upsert_tracks_bulk`` / the live-state helpers are supplied through
  :class:`AlbumSaveHooks` so a test that patches ``routes.ui_routes`` still
  reaches the call (see the note on the hooks).
* The MusicBrainz values arrive on the context (resolved by
  ``album_save_coordinator``) rather than being fetched here: the network call
  and its deadline belong to the orchestration, not to this phase.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

import structlog

#: Canonical writer. Imported at module level so a caller can supply its own
#: reference (see :class:`AlbumSaveHooks`) — the album-page tests patch
#: ``routes.ui_routes.upsert_tracks_bulk`` and expect the patch to be reached.
from db.repositories.tracks import upsert_tracks_bulk

from services.albums.album_save_contract import AlbumSaveInput, AlbumSaveResult
from services.catalog.album_classification_service import normalize_primary_release_type
from helpers.normalization_service import (
    ensure_live_annotation_at_end,
    live_title_label_for_album_type,
)
from services.metadata.album_save_service import (
    apply_album_track_genres_batch,
    persist_album_track_payloads,
    track_keeps_its_own_genres,
)
from services.popularity.stages.album_stage import (
    revert_track_live_state,
    track_carries_live_state,
)

logger = structlog.get_logger(__name__)


def album_type_is_live_state(raw: str | None) -> bool:
    """True when an album-type string describes a LIVE-state release.

    "Live state" covers the forms the tagging pipeline applies and the revert in
    the album save undoes: live, acoustic and unplugged.
    (``helpers.normalization_service.strip_live_acoustic_suffix`` strips all
    three, so they must be recognised together or the revert deletes a label it
    does not consider live.)

    ⚠️ WORD BOUNDARIES, not a substring test. The type strings arrive in several
    shapes — ``album+live`` from the Album Type select, ``Live`` / ``Live Album``
    / ``(live)`` from older writes and the classifier — and a bare substring
    check both misses some of them and matches words that merely CONTAIN a
    marker: ``"delivery"`` contains ``"live"``, so a naive check would classify
    an album called *Delivery* as a live release and strip its titles.

    The OLD guard tested only the two ``+live`` / ``(live)`` spellings, so an
    ``album+acoustic`` release was treated as an ordinary studio album and had
    its ``(Acoustic)`` titles stripped on every save — the acoustic half of the
    same report.

    This is the ONE definition: the database phase calls it directly, and the
    route keeps no delegate for it (a one-line wrapper with no caller outlived
    the move and was removed).
    """
    return bool(re.search(r"\b(?:live|acoustic|unplugged)\b", str(raw or "").lower()))


@dataclass(frozen=True)
class AlbumSaveHooks:
    """Callables the route owns, so its module-level patches are honoured.

    ⚠️ ``upsert_tracks_bulk`` is PASSED IN for the same reason
    ``persist_album_track_payloads`` takes ``write_bulk``: the album-page tests
    stub ``routes.ui_routes.upsert_tracks_bulk`` to count transactions, and a
    hard import here would silently defeat ``monkeypatch.setattr``. The live
    state pair is injected for the same reason (a test disables the cheap
    predicate per row).

    The defaults are the production implementations, so the service is usable —
    and testable — without a route.
    """

    upsert_tracks_bulk: Callable[[list[dict[str, Any]]], Any] = upsert_tracks_bulk
    track_carries_live_state: Callable[[Mapping[str, Any]], bool] = track_carries_live_state
    revert_track_live_state: Callable[[str], bool] = revert_track_live_state


@dataclass
class AlbumSaveContext:
    """Everything the database phase needs, resolved by the route.

    Data only: no request, no form object, no config. Every value is what the
    handler had already decided — an emptied identifier box is represented by the
    resolved ``""`` plus the field's presence in :attr:`form_fields`, never by a
    missing key, so the phase keeps its presence-vs-truthiness gates.
    """

    #: The rows THIS page is scoped to (already sorted, deduped, coerced).
    tracks: list[dict[str, Any]] = field(default_factory=list)
    #: The parsed POST body (aliases, staged review, genre list).
    parsed: AlbumSaveInput = field(default_factory=AlbumSaveInput)
    #: The names the URL resolved to — the fallback identity for album-wide
    #: writes when the form itself did not rename anything.
    artist_name: str = ""
    album_name: str = ""

    # ── Presence semantics ────────────────────────────────────────────────
    #: Every field name the POST body actually carried. "Absent" must mean
    #: "not part of this save" (a partial caller), "present but empty" must
    #: mean "clear it" — the phase cannot tell them apart any other way.
    form_fields: frozenset[str] = frozenset()
    #: Raw ``album_lookup_skip`` value, read only when that field was posted.
    lookup_skip_raw: str = ""
    #: Columns a staged MB review may write. Owned by the route for this
    #: commit; whitelisted so a crafted payload cannot reach an arbitrary
    #: column.
    staged_writable: frozenset[str] = frozenset()

    # ── Resolved album-level form values ──────────────────────────────────
    new_title: str = ""
    new_artist: str = ""
    release_year: str = ""
    original_year: str = ""
    release_title: str = ""
    release_group_disambiguation: str = ""
    album_type: str = ""
    track_artist: str = ""
    track_composer: str = ""
    album_mbid: str = ""
    album_rg_mbid: str = ""
    discogs_id: str = ""
    artist_mbid: str = ""
    genres_str: str = ""
    cover_url: str = ""
    #: The album's genre chips, already split by the contract.
    genres_list: list[str] = field(default_factory=list)

    # ── Presence-gated identifier boxes ───────────────────────────────────
    album_mbid_field: str | None = None
    album_rg_field: str | None = None
    artist_mbid_present: bool = False
    discogs_present: bool = False
    #: The value the page's single "Artist ID" box rendered (the album-artist
    #: column wins), so clearing it removes exactly that column.
    artist_mbid_displayed: str = ""

    # ── Per-track inputs ──────────────────────────────────────────────────
    #: ``<track_id> -> {column: value}`` from the staged Lookup-MBID review.
    staged_updates: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: ``album_<field>`` release values the form carried.
    release_values: dict[str, str] = field(default_factory=dict)
    #: Album-wide disc decisions (see the loop below for why they are
    #: authoritative over a staged value).
    strip_disc_numbers: bool = False
    multi_disc: bool = False

    # ── MusicBrainz backfill (resolved by the route, which awaits it) ─────
    mb_albumartist_mbid: str = ""
    mb_albumtype: str = ""
    mb_albumstatus: str = ""
    mb_releasecountry: str = ""
    mb_originalyear: str = ""
    #: ``None`` = the release did not change (leave the subtitle alone);
    #: ``""`` or text = the new release-group disambiguation.
    mb_release_group_disambiguation: str | None = None
    #: True when the refresh discovered the release group has no
    #: disambiguation (or replaced a stale one); any old edition tagline must
    #: go rather than continue titling the refreshed release group.
    release_group_disambiguation_refreshed: bool = False
    #: True when the save moved the album to a different release-group.
    release_group_changed: bool = False
    #: ``recording_mbid -> {writer, is_cover, original_cover_artist,
    #: musicbrainz_genres, work_mbid}``.
    mb_track_map: dict[str, dict[str, Any]] = field(default_factory=dict)


class AlbumSaveService:
    """Runs the database half of an album save.

    ``apply`` is synchronous and does no I/O of its own beyond the repository
    calls, so the route runs it in a worker thread (as it did with the closure
    it replaces).
    """

    def __init__(self, hooks: AlbumSaveHooks | None = None) -> None:
        self._hooks = hooks or AlbumSaveHooks()

    def apply(self, context: AlbumSaveContext) -> AlbumSaveResult:
        """Build, fill and commit every per-track write for this album.

        Returns the counters and the file jobs the route's file phase consumes.
        Row-level failures are COUNTED (never raised): the page must be able to
        say the save failed instead of claiming there was nothing to change.
        """
        hooks = self._hooks
        result = AlbumSaveResult()

        tracks = context.tracks
        form_fields = context.form_fields
        release_values = context.release_values

        # The album type this save is settling on: a live/acoustic album must
        # leave every track title ending with "(Live)"/"(Acoustic)" — a
        # Lookup-MBID save otherwise writes the bare MusicBrainz release titles
        # and strips the suffix the scan would have added.
        _saved_live_label = ""
        for _type_candidate in (context.album_type, context.mb_albumtype):
            _type_text = str(_type_candidate or "").strip()
            if _type_text:
                _saved_live_label = live_title_label_for_album_type(_type_text)
                break
        if not _saved_live_label:
            for _track in tracks or []:
                _stored_type_candidate = str(
                    _track.get("musicbrainz_albumtype")
                    or _track.get("spotify_album_type")
                    or _track.get("album_type")
                    or _track.get("releasetype")
                    or ""
                ).strip()
                if _stored_type_candidate:
                    _saved_live_label = live_title_label_for_album_type(
                        _stored_type_candidate
                    )
                    break

        # Genres are written through a dedicated repository call rather than
        # through ``payload``, so the loop below never counted them.  Saving an
        # album whose ONLY edit was the genre chips therefore wrote the genres
        # and still reported "No changes were made."  Counted separately.
        #: Tracks that need the album's genre list as a fill. Collected and
        #: written in ONE statement after the loop — a per-track call committed
        #: once per track and made a 100-track save outlive the request.
        _genre_fill_ids: list[Any] = []
        #: Per-track DB payloads are likewise collected so the whole album can
        #: commit in one transaction instead of paying for one session per row.
        _db_payloads: list[dict[str, Any]] = []
        #: File-tag work is COLLECTED and returned to the route, which runs it as
        #: one concurrent phase — see ``_write_album_track_files_concurrently``.
        _file_jobs: list[tuple[Any, dict, Any, bool]] = []
        _UNSET = object()
        if context.mb_release_group_disambiguation is not None:
            _effective_disambig: Any = (
                str(context.mb_release_group_disambiguation).strip() or None
            )
        elif "album_release_group_disambiguation" in form_fields:
            _effective_disambig = (
                str(context.release_group_disambiguation or "").strip() or None
            )
        else:
            _effective_disambig = _UNSET

        for track in tracks:
            track_id = track.get("id")
            if not track_id:
                continue

            payload: dict[str, Any] = {"id": track_id}
            _disambig_changed = False

            if _effective_disambig is not _UNSET:
                _existing_disambig = (
                    str(track.get("release_group_disambiguation") or "").strip()
                    or None
                )
                if _effective_disambig != _existing_disambig:
                    payload["release_group_disambiguation"] = _effective_disambig
                    _disambig_changed = True
            if (
                (
                    context.release_group_changed
                    or context.release_group_disambiguation_refreshed
                    or _disambig_changed
                )
                and "album_albumversion" not in form_fields
                and not str(context.release_values.get("albumversion") or "").strip()
            ):
                # The old Navidrome edition tagline belongs to the previous
                # release/edition and would otherwise title the new one.
                payload["albumversion"] = None

            if context.new_title and context.new_title != track.get("album"):
                payload["album"] = context.new_title

            # The Album Artist box is ALBUM-level. It used to write only
            # ``artist`` (the track performer), so a changed album artist never
            # reached the album_artist frame on the files.
            if context.new_artist and context.new_artist != (
                track.get("album_artist") or track.get("artist")
            ):
                payload["album_artist"] = context.new_artist

            # Backfilled MB album metadata — applied to EVERY track so the
            # audio files carry the complete, consistent tag set.
            if context.mb_albumartist_mbid:
                payload["musicbrainz_albumartistid"] = context.mb_albumartist_mbid
            if context.mb_albumtype:
                payload["musicbrainz_albumtype"] = context.mb_albumtype
            if context.mb_albumstatus:
                payload["musicbrainz_albumstatus"] = context.mb_albumstatus
            if context.mb_releasecountry:
                payload["releasecountry"] = context.mb_releasecountry
            if context.mb_originalyear:
                payload["originalyear"] = context.mb_originalyear

            # ── Per-track MusicBrainz enrichment (writer / cover / genre) ─
            # Tracks that have a related WORK (via the recording's work-rels)
            # get their writer(s) updated; tracks whose work is by a DIFFERENT
            # artist are covers and are marked ``is_cover`` with the original
            # artist attributed.  MB genres are also applied per recording.
            _cover_original_artist: str | None = None
            _cover_renamed_title: str | None = None
            if context.mb_track_map:
                _rec_mbid = str(track.get("recording_mbid") or "").strip()
                _mb_tt = context.mb_track_map.get(_rec_mbid)
                if _mb_tt:
                    if _mb_tt.get("writer") and not context.track_composer:
                        payload["writer"] = _mb_tt["writer"]
                    if _mb_tt.get("is_cover"):
                        payload["is_cover"] = 1
                        _cover_original_artist = str(
                            _mb_tt.get("original_cover_artist") or ""
                        ).strip()
                        if _cover_original_artist:
                            payload["original_cover_artist"] = _cover_original_artist
                    if _mb_tt.get("musicbrainz_genres"):
                        payload["musicbrainz_genres"] = _mb_tt["musicbrainz_genres"]
                    if _mb_tt.get("work_mbid"):
                        payload["musicbrainz_workid"] = _mb_tt["work_mbid"]

            # ── Cover rename + genre (same convention as the cover-detection
            #    area) ─────────────────────────────────────────────────────
            # A confirmed cover is renamed to "Title (Original Artist Cover)"
            # and gets the "Cover" genre, matching the standalone cover
            # detector so the whole library uses one convention.
            if payload.get("is_cover") and _cover_original_artist:
                _cur_title = str(track.get("title") or "").strip()
                if _cur_title and "cover)" not in _cur_title.lower():
                    _cover_renamed_title = (
                        f"{_cur_title} ({_cover_original_artist} Cover)"
                    )
                    payload["title"] = _cover_renamed_title

            # The two years are DISTINCT and stored separately:
            #   year          -> the album's ORIGINAL year (the release group's
            #                    first release), so a reissue groups with the
            #                    original pressing.
            #   release_year  -> THIS edition's year.
            # Falling back to release_year preserves the old behaviour for a
            # library that carries only a single date.
            if context.original_year:
                payload["year"] = context.original_year
            elif context.release_year:
                payload["year"] = context.release_year

            if context.release_year:
                try:
                    payload["release_year"] = int(context.release_year)
                except ValueError:
                    pass
            elif "release_year" in form_fields:
                # An EMPTIED edition-year box means "this edition has no
                # year", so the stored value must go. ``""`` is coerced to
                # NULL for an INTEGER column by
                # ``coerce_track_value_for_pg_type``.
                payload["release_year"] = ""

            # ── The RELEASE NAME (the specific edition) ────────────────
            # ⚠️⚠️ PRESENCE-GATED, NOT TRUTHINESS-GATED — and this is the
            # reported "deleting the release name and saving puts the same
            # one back".
            #
            # ``if release_title:`` treated an EMPTY box as "nothing to say",
            # so the column was simply not in the payload, ``_execute_save``
            # never touched it, and the value the user had just deleted was
            # still there on the next render. The box was write-only in the
            # one direction a user actually needs — removing an edition name
            # the collection no longer holds.
            #
            # Blank is a MEANINGFUL input here, not a missing one: the field's
            # own hint says "Leave blank when the collection holds the
            # original release." So the question is not "is the value
            # empty?" but "did the form CARRY this field?" — the same
            # convention ``album_lookup_skip`` below already uses. A caller
            # that omits the input (a partial save) leaves the column alone.
            if "album_release_title" in form_fields:
                payload["release_title"] = context.release_title

            if context.album_type:
                payload["spotify_album_type"] = context.album_type
                payload["musicbrainz_albumtype"] = context.album_type
                # ``releasetype`` is what the FILE carries (and what Navidrome
                # reads back), so a type chosen here must reach it too — and it
                # is the PRIMARY form, the same normalisation the scan writes.
                # Without it the file kept the old release type, so the album
                # page's choice was contradicted everywhere outside the DB.
                payload["releasetype"] = normalize_primary_release_type(
                    context.album_type
                )
            # ⚠️ ``album_type`` is DELIBERATELY still truthiness-gated, unlike
            # the fields above. Its select cannot render every type the scan
            # can store (``album+acoustic``, ``album+dj-mix``, a mixtape…), and
            # when no option matches the browser falls back to the first one —
            # which is the BLANK "Unknown" option. Presence-gating it would
            # therefore treat "this album's type is not in my list" as "the
            # user cleared it" and wipe a type the page never showed. To clear
            # a type safely the select needs an option for every value first.

            if context.track_artist and context.track_artist != track.get("artist"):
                payload["artist"] = context.track_artist
            if context.track_composer:
                payload["writer"] = context.track_composer

            # ⚠️ PRESENCE-gated, not truthiness-gated. ``None`` clears the
            # column; an omitted form field leaves it untouched.
            if context.album_mbid_field:
                payload["musicbrainz_album_mbid"] = context.album_mbid or None
                # The library stores BOTH spellings of the release id; the
                # album page reads the ``_mbid`` one, so a clear must reach
                # both or the page would keep showing the other.
                payload["musicbrainz_albumid"] = context.album_mbid or None
            if context.album_rg_field:
                _rg_value = context.album_rg_mbid or None
                # ⚠️ A Release id is NOT a Release-Group id. A malformed
                # file can carry the same UUID in both frames (the Vitro
                # case); saving that back keeps the identity invalid and
                # Navidrome cannot group it.
                if (
                    _rg_value
                    and context.album_mbid
                    and _rg_value.casefold() == context.album_mbid.casefold()
                ):
                    _rg_value = None
                payload["musicbrainz_releasegroupid"] = _rg_value
            if context.artist_mbid_present:
                # ⭐ THIS BOX IS THE ALBUM ARTIST ID.
                #
                # The template binds ``artist_mbid`` to
                # ``album_artist_mbid``. The old save copied it onto
                # ``musicbrainz_artistid`` for EVERY track, so saving a
                # compilation stamped the album artist's id (Various
                # Artists) onto each performer — the reported "artist id is
                # the album artist id" corruption, and Navidrome then links
                # the song to the wrong artist.
                payload["musicbrainz_albumartistid"] = context.artist_mbid or None

                _track_artist_key = str(track.get("artist") or "").strip().casefold()
                _album_artist_key = str(
                    context.new_artist
                    or track.get("album_artist")
                    or track.get("artist")
                    or ""
                ).strip().casefold()
                _current_track_mbid = str(
                    track.get("musicbrainz_artistid") or ""
                ).strip()
                _displayed_key = (
                    str(context.artist_mbid_displayed or "").strip().casefold()
                )
                _is_va = _album_artist_key in {
                    "various artists", "variousartist", "va",
                }

                if context.artist_mbid:
                    if _track_artist_key == _album_artist_key:
                        # Single-artist album: the track credit IS the
                        # album artist, so both columns legitimately agree.
                        payload["musicbrainz_artistid"] = context.artist_mbid
                    elif (
                        _is_va
                        and _current_track_mbid.casefold()
                        == context.artist_mbid.casefold()
                    ):
                        # ⚠️ BEFORE the displayed-value mirror: a compilation
                        # row whose "track artist id" IS the album artist's
                        # id is the corruption being repaired, not a value
                        # to keep in step.
                        payload["musicbrainz_artistid"] = None
                    elif _current_track_mbid.casefold() == _displayed_key:
                        # The row's track id was the value this same box
                        # displayed; keep them in step.
                        payload["musicbrainz_artistid"] = context.artist_mbid
                else:
                    # Clearing the album-artist box must not wipe a
                    # DIFFERENT performer's identity on a compilation.
                    if _track_artist_key == _album_artist_key:
                        payload["musicbrainz_artistid"] = None
                    elif _current_track_mbid.casefold() == _displayed_key:
                        payload["musicbrainz_artistid"] = None
            if context.discogs_present:
                payload["discogs_album_id"] = context.discogs_id or None

            if context.cover_url:
                payload["cover_art_url"] = context.cover_url

            # ── Apply this track's staged MusicBrainz review ─────────────
            # Written AFTER the album-level values so a per-track value the
            # user reviewed and kept wins over the album-wide default.
            # Whitelisted fields only; anything else in the payload is ignored.
            _staged_for_track = context.staged_updates.get(str(track_id))
            if _staged_for_track:
                for _sfield, _svalue in _staged_for_track.items():
                    if _sfield not in context.staged_writable:
                        continue
                    # An EXPLICIT empty disc value is a CLEAR, not "nothing to
                    # do": the Lookup-MBID review stages one when the chosen
                    # release is single-disc.
                    if _sfield == "disc_number" and (
                        _svalue is None or str(_svalue).strip() == ""
                    ):
                        payload["disc_number"] = None
                        continue
                    if _svalue is None or str(_svalue).strip() == "":
                        continue
                    payload[_sfield] = _svalue
                    # ``mbid`` is the LEGACY column; the id the scanner,
                    # dedupe and file writer use is ``recording_mbid``.
                    # Writing only the former left the canonical identity
                    # stale after a reviewed correction.
                    if _sfield == "mbid":
                        payload["recording_mbid"] = _svalue
                # A reviewed cover verdict renames the title to the library's
                # "Title (Original Artist Cover)" convention — mirroring the
                # compare/apply path — unless the title was staged explicitly.
                _staged_cover_artist = str(
                    _staged_for_track.get("original_cover_artist") or ""
                ).strip()
                if _staged_for_track.get("is_cover") and _staged_cover_artist:
                    _base_title = str(
                        payload.get("title") or track.get("title") or ""
                    ).strip()
                    if _base_title and "cover)" not in _base_title.lower():
                        payload["title"] = (
                            f"{_base_title} ({_staged_cover_artist} Cover)"
                        )

            # The same presence gate as the fields above: a release field the
            # form did not carry must never be written, or every save would
            # blank metadata the page has no box for. But a field the form DID
            # carry and the user EMPTIED must be cleared — ``if value:`` made
            # each of these boxes write-only, exactly like the Release Name.
            for field_name, value in release_values.items():
                if value or f"album_{field_name}" in form_fields:
                    payload[field_name] = value

            # Single-disc release: strip the per-track disc_number so neither
            # the DB nor the audio file tags carry a meaningless position.
            #
            # ⚠️ THIS IS ALBUM-WIDE AND AUTHORITATIVE. It deliberately
            # overrides a staged value: a one-disc release has no disc 2, so
            # keeping a "staged correction" there would preserve exactly the
            # bogus value the user asked to remove. Multi-disc releases still
            # keep each reviewed disc number.
            #
            # NULL, not "" — the canonical clear (tracks.clear_disc_number)
            # uses NULL; the file writer pushes "" to delete the frame.
            if context.strip_disc_numbers:
                # Skip when it is ALREADY clear. Unconditionally adding the
                # column made every save of a single-disc album count as an
                # update and request a Navidrome rescan, even with no edit.
                _current_disc = str(
                    payload.get("disc_number")
                    if payload.get("disc_number") is not None
                    else (track.get("disc_number") or "")
                ).strip()
                if _current_disc:
                    payload["disc_number"] = None
            elif context.multi_disc:
                # Multi-disc: ensure every track has a non-empty disc_number
                # (default to "1" when unset, and never "0") so the album
                # displays correctly.
                _cur_disc = str(
                    payload.get("disc_number") or track.get("disc_number") or ""
                ).strip()
                if not _cur_disc or _cur_disc == "0":
                    payload["disc_number"] = "1"

            if _saved_live_label:
                _title_for_live_label = str(
                    payload.get("title") or track.get("title") or ""
                ).strip()
                if _title_for_live_label:
                    _normalized_live_title = ensure_live_annotation_at_end(
                        _title_for_live_label, _saved_live_label
                    )
                    if (
                        _normalized_live_title
                        and _normalized_live_title != _title_for_live_label
                    ):
                        payload["title"] = _normalized_live_title

            if context.genres_str:
                # Phase 1 — genres: the DATABASE columns only. The file's
                # genre tag is the popularity scan's job (DB → file), so this
                # pass never writes it.
                #
                # Track-level genres WIN: a track with its own evidence
                # (MusicBrainz, Last.fm, Navidrome, manual, …) keeps it, and
                # the album's list is only a FILL for tracks that have none.
                if track_keeps_its_own_genres(track, _staged_for_track):
                    result.genre_tracks_kept += 1
                else:
                    _genre_fill_ids.append(track_id)

            # Phase 2 — persist: collect the DB payload. The actual write is
            # batched across the whole album after the loop, so we pay for one
            # transaction instead of one session + commit per track.
            if len(payload) > 1:
                _db_payloads.append(payload)

            # Phase 3 — file tags: the cover genre and the single-disc clear.
            #
            # QUEUED, not written inline: the write reads the file twice
            # (``preserve_file_timestamps`` compares the bytes) and rewrites it,
            # so doing it here made the loop one N-fold sequence of disk passes
            # — the wall clock behind the reported **Cloudflare 524** on save.
            # The job carries the payload built above; nothing mutates it after
            # this point, so the worker sees exactly what this track was saved
            # with.
            _file_jobs.append(
                (track_id, track, payload, context.strip_disc_numbers)
            )

            # ── Live-state revert: ONLY when the album is RECLASSIFIED ──────
            #
            # ⚠️ THIS USED TO RUN ON EVERY SAVE OF A NON-LIVE ALBUM, and it
            # DELETED the live/acoustic/unplugged marker from the title.
            #
            # `revert_track_live_state` does two things: it clears the
            # is_live/is_acoustic/album_context_live flags AND it rewrites the
            # title through `strip_live_acoustic_suffix`. So on an ordinary
            # album save, a track whose metadata had just been updated to
            # "Song (Unplugged)" was silently reduced back to "Song" — the
            # reported "saving removes live, unplugged or acoustic from a track
            # even if the metadata had updated to include them".
            #
            # The old guard only asked "is the SAVED type non-live?", which is
            # true for every ordinary album — so it fired essentially always.
            # That is the wrong question. The revert exists to undo tagging the
            # pipeline had applied because it believed the album was live; it is
            # only meaningful when that belief has just CHANGED.
            #
            # This save path cannot express that change either: it never writes
            # is_live / is_acoustic / album_context_live (none is in the payload
            # built above, and none is in the staged whitelist). Nothing about
            # the live state was cleared here, so there is nothing to undo.
            #
            # The correct condition is therefore "the album WAS live and is now
            # being saved as non-live" — a RECLASSIFICATION. The stored type is
            # read from the track rows the page already loaded, so no extra
            # query is introduced. A track-level edit that genuinely clears
            # `is_live` is handled by the track routes, which compare the old
            # and new values directly.
            _stored_type = str(
                track.get("musicbrainz_albumtype")
                or track.get("spotify_album_type")
                or track.get("album_type")
                # See ``category_for_album_row``: the tag/guessed type is a
                # fallback for an unclassified album, never a competing
                # opinion about a classified one.
                or track.get("releasetype")
                or ""
            ).lower()
            # ⚠️ `+acoustic` counts as live-state too. The OLD guard only
            # checked "+live"/"(live)", so an album typed `album+acoustic` was
            # treated as an ordinary album and had its "(Acoustic)" titles
            # stripped on every save — the acoustic half of the same report.
            # `_apply_live_remix_album_tagging` applies the Acoustic label on
            # exactly that type, so the revert must recognise it as live state.
            _stored_type_was_live = album_type_is_live_state(_stored_type)
            _saved_type_is_live = album_type_is_live_state(
                (context.album_type or "").lower()
            )

            if _stored_type_was_live and not _saved_type_is_live:
                # Guard first: the revert opens its own session and re-reads the
                # row, so calling it for every track on a plainly studio album
                # cost one SELECT per track and logged two INFO lines each for
                # no work. ``track_carries_live_state`` inspects the row we
                # already hold and only lets genuinely suspicious tracks through.
                if hooks.track_carries_live_state(track):
                    try:
                        if hooks.revert_track_live_state(str(track_id)):
                            result.reverted_live_count += 1
                    except Exception as revert_err:
                        logger.debug(
                            "Live-state revert failed",
                            track_id=track_id, error=str(revert_err),
                        )

        # ── Phase 2a: the album genre FILL, in one statement ─────────────
        # This used to call ``_apply_album_track_genres`` per track, each
        # with its own session + commit. On a 100-track compilation that is
        # 100 commits inside the save request — the reported timeout.
        if _genre_fill_ids:
            _genre_rows, _genre_failed = apply_album_track_genres_batch(
                _genre_fill_ids, context.genres_str,
            )
            result.genre_only_writes += _genre_rows
            result.genre_write_failures += _genre_failed

        # ── Phase 2b: commit all per-track DB writes in one transaction ──
        # Every payload collected by the loop lands in ONE session + commit
        # instead of one per track (the reported ~68 s DB loop on a 14-track
        # album). Counting is all-or-nothing at the batch level; see
        # ``persist_album_track_payloads``.
        _updated, _failed = persist_album_track_payloads(
            _db_payloads, write_bulk=hooks.upsert_tracks_bulk,
        )
        result.updated_count += _updated
        result.db_failures += _failed

        # ── Phase 2c: the RELEASE IDENTITY is album-wide, not per page ───
        #
        # ⚠️ THE LOOP ABOVE ONLY SEES THE ROWS ON THIS PAGE.
        #
        # ``album_detail`` scopes its row list to ONE release group (the one
        # holding the most tracks), so a folder whose files disagree about
        # their release group renders as an album with the majority's rows
        # and the odd file is simply absent. Saving then wrote the corrected
        # ``musicbrainz_albumid`` to those rows only: the odd file kept the
        # OLD id, the next Navidrome import read it back off the file, and
        # the album re-imported under the wrong release — the reported
        # "I save the metadata and it still keeps importing as SKZ2020".
        #
        # A release id describes the ALBUM, so it must land on every row of
        # that album, on and off the page. This is the same fan-out the
        # album-page button and ``/api/album/update-ids`` already perform;
        # it is repeated here because the page save is how the user actually
        # edits the field.
        if context.album_mbid_field or context.album_rg_field:
            try:
                from services.metadata.album_service import (
                    apply_album_wide_ids,
                )

                # ⚠️ Scope the fan-out to THIS release family. Two albums can
                # share an artist and name (a 2018 EP and a track on a later
                # compilation); an unscoped write gave both the same release
                # id, and the next scan wrote the wrong one back to the
                # files — the reported "keeps reverting to the old release".
                _prev_rg = next(
                    (
                        str(t.get("musicbrainz_releasegroupid") or "").strip()
                        for t in tracks
                        if str(t.get("musicbrainz_releasegroupid") or "").strip()
                    ),
                    "",
                )

                _album_wide = apply_album_wide_ids(
                    artist=(context.new_artist or context.artist_name),
                    album=(context.new_title or context.album_name),
                    album_mbid=(
                        context.album_mbid if context.album_mbid_field else None
                    ),
                    release_group_mbid=(
                        context.album_rg_mbid if context.album_rg_field else None
                    ),
                    clear_album_mbid=(
                        context.album_mbid_field is not None
                        and not context.album_mbid
                    ),
                    previous_release_group_mbid=_prev_rg or None,
                    release_group_disambiguation=(
                        _effective_disambig
                        if _effective_disambig is not _UNSET
                        else None
                    ),
                    # DB phase only. The bounded/background file phase writes
                    # the files; doing 100 file writes here exceeded the save
                    # budget and caused a second 100-file sync to be queued.
                    write_files=False,
                )
                if _album_wide.get("rows_updated", 0) > result.updated_count:
                    # Rows outside this page's scope were corrected too; count
                    # them so the save does not report a partial edit.
                    result.updated_count = int(_album_wide.get("rows_updated") or 0)
                logger.info(
                    "Album save: release identity fanned out album-wide",
                    artist=context.artist_name, album=context.album_name,
                    rows_updated=_album_wide.get("rows_updated"),
                    files_updated=_album_wide.get("files_updated"),
                )
                # A malformed row (its release id was the GROUP id) or a
                # folder assembled from mixed editions is repaired here,
                # using the local tracklist to pick the edition.
                #
                # ⚠️ EXCEPT when the user explicitly CLEARED the release id or
                # marked the album "Do not search album release". Unifying then
                # re-selected a release from the group and put the deleted id
                # straight back on the next refresh.
                _explicit_clear = (
                    context.album_mbid_field is not None
                    and not context.album_mbid
                )
                _lookup_skipped = False
                try:
                    from services.metadata.album_lookup_skip_service import (
                        album_lookup_skip,
                    )

                    _lookup_skipped = album_lookup_skip(
                        context.new_artist or context.artist_name,
                        context.new_title or context.album_name,
                    )
                except Exception:
                    pass
                if "album_lookup_skip" in form_fields:
                    _lookup_skipped = str(
                        context.lookup_skip_raw or ""
                    ).strip().lower() in ("1", "true", "on", "yes")
                try:
                    from services.metadata.album_release_unify_service import (
                        unify_album_release_identity,
                    )

                    if not _explicit_clear and not _lookup_skipped:
                        unify_album_release_identity(
                            context.new_artist or context.artist_name,
                            context.new_title or context.album_name,
                            release_group_mbid=(
                                context.album_rg_mbid or _prev_rg or None
                            ),
                            preferred_release_mbid=context.album_mbid or None,
                            write_files=False,
                        )
                except Exception as _unify_exc:
                    logger.debug(
                        "Album save: release identity unify failed",
                        artist=context.artist_name, album=context.album_name,
                        error=str(_unify_exc),
                    )
            except Exception as _wide_err:
                # Never fatal — the page's own rows are already saved.
                logger.warning(
                    "Album save: album-wide release id fan-out failed",
                    artist=context.artist_name, album=context.album_name,
                    error=str(_wide_err),
                )

        # ── Phase 2d: push the FINAL GENRES to the audio files ───────────
        #
        # ⭐ A SAVED GENRE EDIT USED TO STAY IN THE DATABASE.
        #
        # ``_apply_album_track_genres`` writes ``tracks.genres`` only — the
        # file's genre tag belonged to the popularity scan, which syncs it
        # DB → file via ``sync_album_file_tags``. But the scan only runs on
        # the next popularity pass, so until then Navidrome (which reads the
        # FILES) kept showing the old genres while the page showed the new
        # ones. Reported as "Final Genres show this, but they haven't been
        # pushed to the tracks in Navidrome", and visible in the raw tags:
        # track 01 carried the container's own "Nu Metal/Alternative Metal/
        # Industrial Metal" while the album page listed a different set.
        #
        # Re-uses an existing writer rather than adding a second one, so the
        # file tag and the database keep ONE definition of the value.
        # Album-level, not per track: ``apply_genres_to_album`` resolves each
        # row's path, writes the file and the column together, and reports
        # what it could not reach.
        # ⚠️ ONLY WHEN A GENRE ACTUALLY CHANGED. ``genres_str`` is set on
        # every save of an album with a genre box, so keying off it ran the
        # whole album's tag pass on every unrelated edit (a title fix would
        # re-read and rewrite every file). ``genre_only_writes`` counts the
        # tracks this save actually wrote genres to.
        #
        # ⚠️⚠️ THE FILE WRITE, NOT ``sync_album_file_tags``.
        #
        # That helper is the SCAN's, and its "active genre cleanup" re-derives
        # every track's genres from its own source columns and UPDATEs the
        # database before writing files. Called from a page save it silently
        # replaced the list the user had just chosen: the album fill wrote
        # "Rock, Pop" onto a bare track and the cleanup immediately reverted
        # it to the track's own "Metalcore"
        # (``test_album_save_genre_precedence`` caught exactly that).
        #
        # So this pushes the value that is NOW IN THE DATABASE onto the files,
        # and nothing else. ``apply_genres_to_album`` is the existing writer
        # that does precisely that — DB and files in one pass, one definition.
        if result.genre_only_writes:
            try:
                import inspect

                from services.metadata.album_service import (
                    apply_genres_to_album,
                )

                if "update_db" in inspect.signature(apply_genres_to_album).parameters:
                    _push = apply_genres_to_album(
                        context.new_artist or context.artist_name,
                        context.new_title or context.album_name,
                        context.genres_list,
                        update_db=False,
                    ) or {}
                else:
                    _push = apply_genres_to_album(
                        context.new_artist or context.artist_name,
                        context.new_title or context.album_name,
                        context.genres_list,
                    ) or {}
                logger.info(
                    "Album save: final genres pushed to files",
                    artist=context.artist_name, album=context.album_name,
                    files=_push.get("files_updated", _push.get("updated")),
                    failed=_push.get("failed"),
                )
            except Exception as _genre_file_err:
                # Never fatal — the DB is correct and the next scan retries.
                logger.warning(
                    "Album save: pushing genres to files failed",
                    artist=context.artist_name, album=context.album_name,
                    error=str(_genre_file_err),
                )

        # ── Do-not-search-album-release flag ─────────────────────────────
        # A custom album (not on MusicBrainz/Discogs) can be marked so the
        # album-release lookups are skipped. Written ALBUM-WIDE AFTER the
        # rename below so every track agrees on the final artist/album.
        #
        # ⚠️ PRESENCE-GATED: the checkbox now lives in its OWN card with its
        # own Save button (POST /api/album/lookup-skip), so this big save no
        # longer carries the field. If the handler kept reading
        # ``form.get(...)`` unconditionally, every big save would compute False
        # and CLEAR the flag — and a live-tree save (whose form never had the
        # field at all) would clear a custom album marked from the rebuilt page.
        # "Absent" must mean "not part of this save", so only write when the
        # field was actually posted.
        try:
            if "album_lookup_skip" in form_fields:
                from services.metadata.album_lookup_skip_service import (
                    set_album_lookup_skip,
                )

                _skip_lookup = str(
                    context.lookup_skip_raw or ""
                ).strip().lower() in ("1", "true", "on", "yes")
                set_album_lookup_skip(
                    context.new_artist or context.artist_name,
                    context.new_title or context.album_name,
                    _skip_lookup,
                )
        except Exception as _skip_lookup_err:
            logger.debug(
                "Album lookup-skip flag write failed", error=str(_skip_lookup_err)
            )

        result.file_jobs = _file_jobs
        return result


def run_album_db_phase(
    context: AlbumSaveContext,
    hooks: AlbumSaveHooks | None = None,
) -> AlbumSaveResult:
    """Run the album save's database phase for ``context``.

    Thin module-level entry point: the route hands this to
    ``asyncio.to_thread`` exactly as it did with the closure it replaces.
    """
    return AlbumSaveService(hooks).apply(context)

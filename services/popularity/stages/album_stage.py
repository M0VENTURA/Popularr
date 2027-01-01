"""Album enrichment/statistics stage.

Orchestrates album-level enrichment during a popularity scan while delegating
to existing services.enrichment.* and services.metadata.* modules.

This rebuild adds:
- start, completion, failure, skip and heartbeat logs for every scan section
- provider-level album-art logging
- a single shared heartbeat monitor rather than a thread per call
- defensive result parsing
- UTC-aware cache timestamps
- same-session genre updates to avoid nested write transactions/SQLite locks
- consistent exception logging with elapsed time

Correctness controls added in this revision:
- MusicBrainz secondary types (live/acoustic/remix/compilation) must be
  corroborated by the local album or track titles before they are adopted.
  An uncorroborated "+live" classification previously renamed every studio
  track on the album to "... (Live)" and wrote that to the audio files.
- Per-album re-entrancy guard so two pipelines cannot enrich the same album
  concurrently.
- Per-row SAVEPOINTs in write loops, so one failed row cannot abort the whole
  PostgreSQL transaction and silently drop every remaining update.
- Release MBID resolution is skipped when no track actually needs one.

Correctness control added in THIS revision:
- The corroboration guard above is deliberately conservative about what it
  writes to track TITLES and to the persisted, user-facing album type: an
  uncorroborated "+live"/"+acoustic" classification is downgraded to a plain
  "album" so nothing gets destructively retitled. That downgrade previously
  discarded the raw MusicBrainz classification entirely -- once corroboration
  failed, no field anywhere retained the fact that MusicBrainz itself reported
  the release as live, which meant a downstream consumer that only needs to
  know "is this release live" for a NON-destructive purpose (e.g. gating
  Last.fm's title-based version matching so it doesn't merge a live track's
  listener count with its studio namesake) had no way to find that out for an
  album whose local title/track-title heuristics happened not to corroborate
  it. ``_resolve_album_type`` now also returns the raw, pre-corroboration
  MusicBrainz type alongside the safe/corroborated one, and ``enrich_album``
  surfaces it as ``musicbrainz_secondary_type_raw`` on its result so callers
  that only need a read-only "is this live" signal are not limited by the
  title-corroboration heuristic that (correctly) still guards retitling and
  the persisted album type.
"""
from __future__ import annotations

import itertools
import json
import os
import re
import threading
import time
from collections import Counter, OrderedDict
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterator, TypeVar

import httpx
import structlog
from sqlalchemy import bindparam, text

from db.engine import db_session
from db.utils import row_get
from services.catalog.album_classification_service import (
    classify_compilation_category,
    detect_live_album_type,
    detect_greatest_hits_album,
    is_alternate_or_bonus_title,
    is_live_or_alternate_album,
    is_live_or_unplugged_track_title,
    normalize_primary_release_type,
)
from services.enrichment.album_art_service import (
    fetch_album_art_from_musicbrainz,
    save_album_art_to_db,
)
from services.enrichment.artist_bio_service import get_artist_biography
from services.enrichment.musicbrainz_service import (
    get_shared_mb_client,
    get_shared_mb_service,
)
from helpers.normalization_service import (
    append_annotation_once,
    ensure_live_annotation_at_end,
    live_title_label_for_album_type,
    strip_ep_marker,
    strip_live_acoustic_suffix,
)
Logger = structlog.get_logger(__name__)
T = TypeVar("T")

_SLOW_CALL_HEARTBEAT_SECONDS = max(
    5.0,
    float(os.getenv("ENRICHMENT_HEARTBEAT_SECONDS", "30")),
)
_MONITOR_TICK_SECONDS = 2.0
_HTTP_TIMEOUT = httpx.Timeout(
    connect=float(os.getenv("ENRICHMENT_HTTP_CONNECT_TIMEOUT", "5")),
    read=float(os.getenv("ENRICHMENT_HTTP_READ_TIMEOUT", "15")),
    write=float(os.getenv("ENRICHMENT_HTTP_WRITE_TIMEOUT", "15")),
    pool=float(os.getenv("ENRICHMENT_HTTP_POOL_TIMEOUT", "5")),
)

_MAX_ARTWORK_BYTES = int(os.getenv("ENRICHMENT_MAX_ARTWORK_BYTES", str(20 * 1024 * 1024)))
#: Above this many local tracks a release is album-sized, so an EP/Single
#: release group with the same name cannot be its identity.
_ALBUM_SIZED_MIN_TRACKS = 6

_ARTIST_MEMBERS_TTL_DAYS = int(os.getenv("ARTIST_MEMBERS_TTL_DAYS", "7"))


def _lookup_artist_members(artist: str, mb_client: Any) -> list[dict[str, Any]]:
    results = mb_client.search_artists(artist, limit=5)
    if not results:
        return []
    preferred = next(
        (a for a in results if (a.get("type") or "").lower() in {"group", "orchestra", "choir"}),
        results[0],
    )
    artist_mbid = preferred.get("id")
    if not artist_mbid:
        return []
    return mb_client.get_artist_members(artist_mbid) or []


def _safe_error(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


@contextmanager
def _log_section(section: str, **context: Any) -> Iterator[None]:
    start = time.monotonic()
    Logger.debug("[ENRICH] section started", section=section, **context)
    try:
        yield
    except Exception as exc:
        Logger.exception(
            "[ENRICH] section failed",
            section=section,
            elapsed_s=round(time.monotonic() - start, 3),
            error=_safe_error(exc),
            **context,
        )
        raise
    else:
        Logger.debug(
            "[ENRICH] section completed",
            section=section,
            elapsed_s=round(time.monotonic() - start, 3),
            **context,
        )


_INFLIGHT_LOCK = threading.Lock()
_INFLIGHT: "OrderedDict[int, dict[str, Any]]" = OrderedDict()
_INFLIGHT_IDS = itertools.count()
_MONITOR_THREAD: threading.Thread | None = None
_MONITOR_INIT_LOCK = threading.Lock()


def _monitor_loop() -> None:
    while True:
        time.sleep(_MONITOR_TICK_SECONDS)
        now = time.monotonic()
        due: list[dict[str, Any]] = []
        with _INFLIGHT_LOCK:
            for entry in _INFLIGHT.values():
                if now >= entry["next_warn"]:
                    entry["next_warn"] = now + _SLOW_CALL_HEARTBEAT_SECONDS
                    due.append(
                        {
                            "section": entry["section"],
                            "elapsed_s": round(now - entry["started"], 1),
                            "context": entry["context"],
                        }
                    )
        for item in due:
            Logger.warning(
                "[ENRICH] section still running",
                section=item["section"],
                elapsed_s=item["elapsed_s"],
                **item["context"],
            )


def _ensure_monitor() -> None:
    global _MONITOR_THREAD
    if _MONITOR_THREAD is not None and _MONITOR_THREAD.is_alive():
        return
    with _MONITOR_INIT_LOCK:
        if _MONITOR_THREAD is None or not _MONITOR_THREAD.is_alive():
            _MONITOR_THREAD = threading.Thread(
                target=_monitor_loop,
                name="enrichment-heartbeat-monitor",
                daemon=True,
            )
            _MONITOR_THREAD.start()


def _call_with_heartbeat(
    section: str,
    func: Callable[..., T],
    *args: Any,
    log_context: dict[str, Any] | None = None,
    **kwargs: Any,
) -> T:
    from services.scan_work_cancel import check_cancelled

    check_cancelled()
    context = dict(log_context or {})
    start = time.monotonic()
    _ensure_monitor()
    call_id = next(_INFLIGHT_IDS)
    with _INFLIGHT_LOCK:
        _INFLIGHT[call_id] = {
            "section": section,
            "started": start,
            "context": context,
            "next_warn": start + _SLOW_CALL_HEARTBEAT_SECONDS,
        }

    Logger.debug("[ENRICH] call started", section=section, **context)
    try:
        result = func(*args, **kwargs)
        check_cancelled()
    except Exception as exc:
        Logger.exception(
            "[ENRICH] call failed",
            section=section,
            elapsed_s=round(time.monotonic() - start, 3),
            error=_safe_error(exc),
            **context,
        )
        raise
    else:
        Logger.debug(
            "[ENRICH] call completed",
            section=section,
            elapsed_s=round(time.monotonic() - start, 3),
            **context,
        )
        return result
    finally:
        with _INFLIGHT_LOCK:
            _INFLIGHT.pop(call_id, None)


@contextmanager
def _row_savepoint(session: Any) -> Iterator[None]:
    nested = session.begin_nested()
    try:
        yield
    except Exception:
        try:
            nested.rollback()
        except Exception:
            pass
        raise
    else:
        if nested.is_active:
            nested.commit()


_ACTIVE_ALBUMS_LOCK = threading.Lock()
_ACTIVE_ALBUMS: dict[tuple[str, str], float] = {}


@contextmanager
def _album_scan_guard(artist: str, album: str) -> Iterator[bool]:
    key = (str(artist or "").casefold().strip(), str(album or "").casefold().strip())
    with _ACTIVE_ALBUMS_LOCK:
        started = _ACTIVE_ALBUMS.get(key)
        if started is not None:
            Logger.warning(
                "[ENRICH] album scan already in progress",
                artist=artist,
                album=album,
                running_for_s=round(time.monotonic() - started, 1),
            )
            acquired = False
        else:
            _ACTIVE_ALBUMS[key] = time.monotonic()
            acquired = True
    try:
        yield acquired
    finally:
        if acquired:
            with _ACTIVE_ALBUMS_LOCK:
                _ACTIVE_ALBUMS.pop(key, None)


def _sanitize_release_name(album_name: str) -> str:
    if not album_name:
        return ""
    cleaned = re.sub(
        r"\s*[\(\[].*?(edition|deluxe|remaster|version|bonus|expanded|explicit|clean).*?[\)\]]",
        "",
        album_name,
        flags=re.IGNORECASE,
    ).strip()
    return cleaned or album_name


_RICH_TYPE_MARKERS: tuple[tuple[str, str], ...] = (
    ("+compilation", "album+compilation"),
    ("+soundtrack", "album+soundtrack"),
    ("+live", "album+live"),
    ("+acoustic", "album+acoustic"),
    ("+remix", "album+remix"),
    ("+spokenword", "album+spokenword"),
    ("+demo", "album+demo"),
    ("+fieldrecording", "album+fieldrecording"),
    ("+dj-mix", "album+dj-mix"),
    ("+mixtape/street", "album+mixtape/street"),
    ("+interview", "album+interview"),
    ("+audiobook", "album+audiobook"),
    ("+audio drama", "album+audio drama"),
    ("+score", "album+score"),
    ("(soundtrack)", "album+soundtrack"),
    ("(live)", "album+live"),
    ("(compilation)", "album+compilation"),
    ("(remix)", "album+remix"),
)

_COMPILATION_ARTISTS = frozenset(
    {"various artists", "various artists –", "various", "compilation", "soundtrack"}
)
_HETEROGENEOUS_MARKERS = (
    "+compilation", "(compilation)", "+soundtrack", "(soundtrack)",
    "+live", "(live)", "+remix", "(remix)", "+spokenword", "(spokenword)",
)

_LIVE_ALBUM_PATTERNS = (
    r"\blive\s+at\b", r"\blive\s+in\b", r"\blive\s+from\b",
    r"\blive\s+session\b", r"[\(\[]live[\)\]]\s*$",
    r"-\s*live\s*$", r",\s*live\s*$", r"\+\s*live\s*$",
    r"live\s+recording\b", r"live\s+tour\b", r"\bin\s+concert\b",
    r"\bunplugged\b", r"\bacoustic\b",
)

_DESTRUCTIVE_SECONDARY_TYPES = ("+live", "+acoustic", "+remix", "+compilation")
_LIVE_TRACK_CORROBORATION_RATIO = 0.5

#: Words that mark a release as a remix/rework collection IN ITS TITLE.
#:
#: ⚠️ The old test was a bare ``"remix" in album``, which is why a genuine
#: remix album called "New Old Songs" could never pass. These are the spellings
#: a remix collection actually uses; they are NOT a guess at the album's
#: content, only an acknowledgement that the wording varies.
_REMIX_ALBUM_TITLE_MARKERS: tuple[str, ...] = (
    "remix", "remixes", "remixed", "re-mix", "re-mixed",
    "rework", "reworked", "re-work", "re-works",
    "refix", "refixed", "dub mix", "dubmix",
)

#: A TRACK title that says it is a remix/alternate version.
_REMIX_TRACK_TITLE_RE = re.compile(
    r"\bremix(?:es|ed)?\b|\bre-mix(?:es|ed)?\b|\breworked?\b|\brefix(?:ed)?\b|\bdub\s?mix\b",
    re.IGNORECASE,
)

#: Share of track titles that must carry a remix marker to corroborate
#: ``album+remix`` when the ALBUM title does not (a text-search match on a remix
#: album whose title is uninformative, e.g. "Greatest Hits Remixed" retitled).
#: Mirrors ``_LIVE_TRACK_CORROBORATION_RATIO`` on purpose: the same evidence
#: standard for every secondary type.
_REMIX_TRACK_CORROBORATION_RATIO = 0.5


def _rich_stored_album_type(raw: str | None) -> str | None:
    text = str(raw or "").strip().lower()
    if not text:
        return None

    if "+" in text:
        primary = text.partition("+")[0].strip()
        if not primary:
            return None
        return text

    for marker, resolved in _RICH_TYPE_MARKERS:
        if marker in text:
            return resolved

    if text in {"ep", "single"}:
        return text

    try:
        from services.catalog.release_categories import _resolve_mb_secondary
        secondary = _resolve_mb_secondary(text)
    except Exception:
        secondary = None
    if secondary:
        return f"album+{secondary}"

    return None


def _stored_album_type(tracks: list[dict[str, Any]] | None) -> str:
    values = {
        str(t.get("musicbrainz_albumtype") or t.get("musicbrainz_album_type") or "").strip().lower()
        for t in tracks or []
        if str(t.get("musicbrainz_albumtype") or t.get("musicbrainz_album_type") or "").strip()
    }
    return next(iter(values)) if len(values) == 1 else ""


def _album_title_has_ep_marker(album: str) -> bool:
    """True when the album name ends with an explicit EP marker."""
    text = str(album or "").strip()
    if not text:
        return False
    stripped = strip_ep_marker(text)
    return bool(stripped) and stripped != text


def _title_detected_album_type(
    artist: str,
    album: str,
    album_artist: str | None,
) -> str:
    """The TITLE-ONLY heuristic result (no stored type consulted).

    ⚠️ IT NO LONGER INFERS ``+compilation`` FROM THE NAME.

    The greatest-hits token match here classified real studio albums as
    compilations whenever the title merely contained "best of", "collection",
    "anthology" or "singles" — Alien Ant Farm's "ANThology" was the reported
    case, and "Best of Both Worlds" / "The Best of Me" behave the same way. The
    user has asked for compilation to come only from real MusicBrainz type data:

        "I'm happy to remove the manual lookup and ignore compilation with no
         musicbrainz data."

    The remaining markers are kept because they describe something the title
    genuinely states and that nothing else can supply for an unenriched album —
    a live record, a soundtrack, a remix collection, a single. A name that says
    none of those is a plain album, which is the common case.

    ⚠️ The ``_COMPILATION_ARTISTS`` branch STAYS: an album whose ARTIST is
    literally "Various Artists" / "Compilation" is a compilation by identity,
    not by name guesswork.
    """
    artist_lower = (artist or "").casefold().strip()
    album_lower = (album or "").casefold().strip()
    album_artist_lower = (album_artist or "").casefold().strip()

    if artist_lower in _COMPILATION_ARTISTS or album_artist_lower in _COMPILATION_ARTISTS:
        return "album+compilation"

    if "soundtrack" in album_lower:
        return "album+soundtrack"
    if any(re.search(pattern, album_lower) for pattern in _LIVE_ALBUM_PATTERNS):
        return "album+live"
    if "+remix" in album_lower or "(remix)" in album_lower:
        return "album+remix"
    if _album_title_has_ep_marker(album):
        return "ep"
    # A release explicitly marked as a single is a SINGLE even when its file
    # tags carry no release type. Navidrome/library naming commonly uses
    # ``Guardian [Single]`` / ``Song (Single)`` / ``Song - Single``.
    if re.search(
        r"(?:[\[(]\s*single\s*[\])]|(?:^|\s[-–—:]\s*)single)\s*$",
        album_lower,
    ):
        return "single"

    return "album"


def _detect_album_type(
    artist: str,
    album: str,
    album_artist: str | None,
    spotify_type: str | None,
) -> str:
    raw_stored = str(spotify_type or "").strip().lower()
    stored = _rich_stored_album_type(raw_stored)
    if stored and stored not in {"ep", "single"}:
        return stored

    # An explicit EP marker in the album name is release-type evidence, and
    # must not be masked by a stale plain "album"/"single" stored type.
    if _album_title_has_ep_marker(album):
        return "ep"

    if stored:
        return stored

    # ⭐ A PLAIN STORED TYPE IS STILL A TYPE TAG.
    #
    # ``_rich_stored_album_type`` returns None for plain "album" because it has
    # no secondary, so a stored "album" used to fall through to the TITLE
    # heuristic — "ANThology" then became ``album+compilation`` during a
    # popularity scan even though the tag said album. The exception is a
    # compilation ARTIST placeholder, whose identity itself is the evidence.
    if raw_stored in {"album", "ep", "single"}:
        artist_lower = (artist or "").casefold().strip()
        album_artist_lower = (album_artist or "").casefold().strip()
        if (
            artist_lower in _COMPILATION_ARTISTS
            or album_artist_lower in _COMPILATION_ARTISTS
        ):
            return "album+compilation"
        return raw_stored

    return _title_detected_album_type(artist, album, album_artist)


def _album_title_suggests_live(album: str) -> bool:
    try:
        return is_live_or_alternate_album(album)
    except Exception:
        return any(re.search(pattern, (album or "").casefold()) for pattern in _LIVE_ALBUM_PATTERNS)


def _live_track_ratio(tracks: list[dict[str, Any]]) -> tuple[int, int]:
    titled = [str(track.get("title") or "") for track in tracks or []]
    titled = [title for title in titled if title.strip()]
    if not titled:
        return 0, 0
    live = 0
    for title in titled:
        try:
            if is_live_or_unplugged_track_title(title):
                live += 1
        except Exception:
            continue
    return live, len(titled)


def _remix_track_ratio(tracks: list[dict[str, Any]]) -> tuple[int, int]:
    """``(tracks_with_a_remix_marker, tracks_examined)`` for an album."""
    titled = [str(track.get("title") or "") for track in tracks or []]
    titled = [title for title in titled if title.strip()]
    if not titled:
        return 0, 0
    marked = sum(1 for title in titled if _REMIX_TRACK_TITLE_RE.search(title))
    return marked, len(titled)


def _album_title_suggests_remix(album: str) -> bool:
    lower = (album or "").casefold()
    return any(marker in lower for marker in _REMIX_ALBUM_TITLE_MARKERS)


def _mb_type_is_corroborated(
    mb_type: str,
    album: str,
    tracks: list[dict[str, Any]],
    context: dict[str, Any],
) -> bool:
    """Should MusicBrainz's secondary type be APPLIED, or discarded?

    This guard exists because a secondary type RETITLES tracks (a remix or a
    live take is a different recording), and a *text search* can bind an album
    to the wrong release group. So an unsupported type is discarded.

    ⭐⭐ IT MUST NOT OVERRULE AN ALBUM THAT IS MBID-BOUND. When the album already
    carries a release-group MBID, MusicBrainz's answer is about THAT release
    group — there is no text-search risk left to guard against, and overriding
    it is the same mistake the rest of this codebase calls out as "not
    MBID-first". Measured on Limp Bizkit's "New Old Songs" (a genuine remix
    album): its title says nothing about remixes, so the title check rejected
    MusicBrainz, and a fresh scan classified a remix album as a studio album.

    ⚠️ For a text search the corroboration stays — but for ``+remix`` it is no
    longer TITLE-ONLY. Track titles are consulted exactly as they already are
    for ``+live``, because "New Old Songs" is the normal shape of a remix
    album's name and requiring the word in the album title was never a real
    test of anything.
    """
    lower = (mb_type or "").casefold()
    marker = next(
        (value for value in _DESTRUCTIVE_SECONDARY_TYPES if value in lower),
        "",
    )
    if not marker:
        return True

    # ── MBID-first: a bound release group IS the corroboration ──────────────
    try:
        bound_release_group = _stored_release_group_mbid(tracks)
    except Exception:
        bound_release_group = ""
    if bound_release_group:
        Logger.debug(
            "[ENRICH] MusicBrainz secondary type accepted — album is bound to "
            "its release group by MBID",
            musicbrainz_type=mb_type,
            release_group_mbid=bound_release_group,
            **context,
        )
        return True

    # ── The stored type already says this: MusicBrainz is CONFIRMING it ─────
    # ⚠️ Without this the reported log contradicted itself — a warning saying
    # the type was "rejected" immediately followed by
    # ``Album enriched: … (type=album+remix)``, because the stored value
    # survived while MusicBrainz's agreement was thrown away. An answer that
    # matches what the album already carries is corroboration, not a guess.
    try:
        stored_rich = _rich_stored_album_type(_stored_album_type(tracks))
    except Exception:
        stored_rich = None
    if stored_rich and stored_rich.casefold() == lower:
        Logger.debug(
            "[ENRICH] MusicBrainz secondary type confirms the stored type",
            musicbrainz_type=mb_type,
            stored_album_type=stored_rich,
            **context,
        )
        return True

    if marker == "+remix":
        # ⭐⭐ ``+remix`` IS NOT A DESTRUCTIVE TYPE, SO IT NEEDS NO RETITLING
        # EVIDENCE.
        #
        # This guard exists to stop a bad match RENAMING files:
        # ``_apply_live_remix_album_tagging`` rewrites ``title`` for ``+live``
        # and ``+acoustic``. For ``+remix`` it sets ``is_remix = 1`` and injects
        # the "Remix" genre — the title is never touched. Requiring the album
        # TITLE to say "remix" therefore failed the case it most needed to pass:
        # Limp Bizkit's "New Old Songs" is a remix album, MusicBrainz says so,
        # and the name simply does not contain the word.
        #
        # ⚠️ The evidence checks below are kept as a WARNING so a wrong
        # classification is still visible in the log — but they no longer
        # discard MusicBrainz's answer. Losing a genuine remix album (classified
        # as a studio album, so it stops appearing under Remix) is a worse
        # outcome than one track carrying an ``is_remix`` flag it did not earn.
        has_title_marker = _album_title_suggests_remix(album)
        remix_tracks, total_tracks = _remix_track_ratio(tracks)
        has_track_evidence = bool(
            total_tracks and (remix_tracks / total_tracks) >= _REMIX_TRACK_CORROBORATION_RATIO
        )
        if has_title_marker or has_track_evidence:
            Logger.debug(
                "[ENRICH] MusicBrainz secondary type corroborated by " + (
                    "the album title" if has_title_marker else "track titles"
                ),
                musicbrainz_type=mb_type,
                remix_track_count=remix_tracks,
                track_count=total_tracks,
                **context,
            )
        else:
            Logger.warning(
                "[ENRICH] MusicBrainz remix type applied without title or track "
                "evidence — remix does not retitle tracks, so it is kept; check "
                "this album if it is not really a remix release",
                musicbrainz_type=mb_type,
                remix_track_count=remix_tracks,
                track_count=total_tracks,
                **context,
            )
        return True

    if marker == "+compilation":
        # ⭐ MUSICBRAINZ'S COMPILATION ANSWER IS ACCEPTED, NOT SECOND-GUESSED.
        #
        # This used to require the album TITLE to carry a compilation-ish word
        # ("compilation"/"best"/"hits") or a greatest-hits token, and DISCARDED
        # MusicBrainz's answer otherwise. That is the veto that produced the
        # reported "moved to the incorrect release from an album to a
        # compilation based on the name" — and, in the other direction, it threw
        # away correct compilation markings for any release whose name gives no
        # hint (a band's self-titled rarities set, a label's untitled collection).
        #
        # MusicBrainz models this as a secondary TYPE on the release group, set
        # by editors with the whole release in front of them — exactly the
        # "MBID-first" principle the rest of this function already applies to
        # ``+remix`` and ``+live``. A name check is the weaker signal every
        # time, so a warning is kept for the log and the verdict stands.
        if not (
            detect_greatest_hits_album(album, context.get("artist", ""))
            or "compilation" in (album or "").casefold()
        ):
            Logger.debug(
                "[ENRICH] MusicBrainz compilation type applied without a title "
                "marker — the type is authoritative, the name is not a test",
                musicbrainz_type=mb_type,
                **context,
            )
        return True

    if _album_title_suggests_live(album):
        return True

    live_tracks, total_tracks = _live_track_ratio(tracks)
    if total_tracks and (live_tracks / total_tracks) >= _LIVE_TRACK_CORROBORATION_RATIO:
        Logger.debug(
            "[ENRICH] MusicBrainz secondary type corroborated by track titles",
            musicbrainz_type=mb_type,
            live_track_count=live_tracks,
            track_count=total_tracks,
            **context,
        )
        return True

    Logger.warning(
        "[ENRICH] MusicBrainz secondary type rejected",
        reason=(
            "neither the album title nor the track titles corroborate a live "
            "or acoustic release; refusing to retitle tracks"
        ),
        musicbrainz_type=mb_type,
        live_track_count=live_tracks,
        track_count=total_tracks,
        **context,
    )
    return False


def _persist_artist_external_ids(artist: str, mbid: str | None = None, discogs_id: str | None = None) -> None:
    if not artist:
        return
    try:
        with db_session() as session:
            session.execute(
                text("""
                    INSERT INTO artists (id, name, musicbrainz_artistid, discogs_artist_id)
                    VALUES (:name, :name, :mbid, :did)
                    ON CONFLICT (name) DO UPDATE SET
                        musicbrainz_artistid = COALESCE(NULLIF(EXCLUDED.musicbrainz_artistid, ''), artists.musicbrainz_artistid),
                        discogs_artist_id = COALESCE(NULLIF(EXCLUDED.discogs_artist_id, ''), artists.discogs_artist_id)
                """),
                {"name": artist, "mbid": mbid or "", "did": discogs_id or ""}
            )
    except Exception as exc:
        Logger.debug("Artist external Ids persistence failed", artist=artist, error=str(exc))


def _http_get_bytes(url: str, *, section: str, context: dict[str, Any]) -> bytes | None:
    response = _call_with_heartbeat(
        section,
        httpx.get,
        url,
        timeout=_HTTP_TIMEOUT,
        follow_redirects=True,
        log_context=context,
    )
    if response.status_code != 200:
        Logger.debug(
            "[ENRICH] artwork HTTP response had no usable image",
            section=section,
            status_code=response.status_code,
            **context,
        )
        return None
    content = response.content or None
    if content and len(content) > _MAX_ARTWORK_BYTES:
        Logger.warning(
            "[ENRICH] artwork rejected",
            reason="response exceeded maximum artwork size",
            section=section,
            byte_count=len(content),
            **context,
        )
        return None
    return content


def _fetch_album_art_with_fallback(
    artist: str,
    album: str,
    discogs_token: str | None = None,
) -> str | None:
    clean_album = _sanitize_release_name(album)
    context = {"artist": artist, "album": album}
    _had_provider_error = False

    Logger.debug("[ENRICH] album-art pipeline started", **context)

    try:
        from services.enrichment.album_art_service import album_art_miss_is_cached

        if album_art_miss_is_cached(artist, album, discogs_token):
            Logger.debug("[ENRICH] album art shared miss cache hit", **context)
            return "cached"
    except Exception:
        pass

    _cached_blob = None
    _cached_source = ""
    try:
        from db.repositories.metadata import fetch_album_art_record

        cached = _call_with_heartbeat(
            "album_art.cache",
            fetch_album_art_record,
            artist=artist,
            album=album,
            log_context=context,
        )
        if isinstance(cached, (tuple, list)) and cached:
            _cached_blob = cached[0]
            _cached_source = str(cached[2] if len(cached) > 2 else "") or ""

        if _cached_blob:
            from services.enrichment.album_art_service import navidrome_art_may_replace

            if not navidrome_art_may_replace(_cached_source):
                Logger.debug("[ENRICH] album art cache hit", source=_cached_source or "cached", **context)
                return "cached"
            Logger.debug(
                "[ENRICH] album art cache hit (provider art — checking Navidrome first)",
                source=_cached_source or "unknown",
                **context,
            )
        else:
            Logger.debug("[ENRICH] album art cache miss", **context)
    except Exception as exc:
        Logger.warning("[ENRICH] album-art cache check failed", error=_safe_error(exc), **context)

    try:
        from services.enrichment.album_art_service import fetch_album_art_from_navidrome
        data = _call_with_heartbeat(
            "album_art.navidrome",
            fetch_album_art_from_navidrome,
            artist,
            album,
            log_context=context,
        )
        if data:
            _call_with_heartbeat(
                "album_art.navidrome.persist",
                save_album_art_to_db,
                artist,
                album,
                data,
                source="navidrome",
                log_context=context,
            )
            return "navidrome"
        Logger.debug("[ENRICH] Navidrome returned no album art", **context)
        try:
            from services.enrichment.album_art_service import _navidrome_art_state

            if getattr(_navidrome_art_state, "error", False):
                _had_provider_error = True
        except Exception:
            pass
    except Exception as exc:
        _had_provider_error = True
        Logger.warning("[ENRICH] Navidrome album-art provider failed", error=_safe_error(exc), **context)

    if _cached_blob:
        Logger.debug("[ENRICH] album art kept", source=_cached_source or "cached", **context)
        return "cached"

    try:
        from services.metadata.album_lookup_skip_service import album_lookup_skip
        _skip_album_lookup = album_lookup_skip(artist, album)
    except Exception:
        _skip_album_lookup = False
    if _skip_album_lookup:
        Logger.debug(
            "[ENRICH] album-art online providers skipped",
            reason="do-not-search-album-release",
            **context,
        )
        return "cached" if _cached_source else None

    try:
        data = _call_with_heartbeat(
            "album_art.musicbrainz_caa",
            fetch_album_art_from_musicbrainz,
            artist,
            clean_album,
            log_context=context,
        )
        if data:
            _call_with_heartbeat(
                "album_art.musicbrainz_caa.persist",
                save_album_art_to_db,
                artist,
                album,
                data,
                source="musicbrainz",
                log_context=context,
            )
            return "musicbrainz"
        Logger.debug("[ENRICH] MusicBrainz/CAA returned no album art", **context)
    except Exception as exc:
        _had_provider_error = True
        Logger.warning("[ENRICH] MusicBrainz/CAA album-art provider failed", error=_safe_error(exc), **context)

    try:
        from api_clients.audiodb import get_album_artwork
        art_url = _call_with_heartbeat(
            "album_art.audiodb.lookup",
            get_album_artwork,
            artist,
            clean_album,
            log_context=context,
        )
        if art_url:
            data = _http_get_bytes(str(art_url), section="album_art.audiodb.download", context=context)
            if data:
                _call_with_heartbeat(
                    "album_art.audiodb.persist",
                    save_album_art_to_db,
                    artist,
                    album,
                    data,
                    source="audiodb",
                    log_context=context,
                )
                return "audiodb"
        Logger.debug("[ENRICH] AudioDB returned no album art", **context)
    except Exception as exc:
        _had_provider_error = True
        Logger.warning("[ENRICH] AudioDB album-art provider failed", error=_safe_error(exc), **context)

    token_is_valid = bool(
        discogs_token
        and len(discogs_token) >= 10
        and discogs_token.casefold() not in {"your_discogs_token", "your_token", "placeholder"}
    )
    if not token_is_valid:
        Logger.debug("[ENRICH] Discogs album-art provider skipped", reason="token unavailable", **context)
    else:
        try:
            from api_clients.discogs_http import DiscogsHttpClient
            client = DiscogsHttpClient(discogs_token)
            results = _call_with_heartbeat(
                "album_art.discogs.lookup",
                client.search_database,
                {
                    "q": f"{artist} {clean_album}",
                    "type": "release",
                    "per_page": 5,
                },
                log_context=context,
            ) or []
            cover_url = None
            for _result in results:
                if isinstance(_result, dict):
                    cover_url = (
                        _result.get("cover_image")
                        or _result.get("thumb")
                        or _result.get("cover")
                    )
                    if cover_url:
                        break
            if cover_url:
                data = _http_get_bytes(str(cover_url), section="album_art.discogs.download", context=context)
                if data:
                    _call_with_heartbeat(
                        "album_art.discogs.persist",
                        save_album_art_to_db,
                        artist,
                        album,
                        data,
                        source="discogs",
                        log_context=context,
                    )
                    return "discogs"
            Logger.debug("[ENRICH] Discogs returned no album art", **context)
        except Exception as exc:
            _had_provider_error = True
            Logger.warning("[ENRICH] Discogs album-art provider failed", error=_safe_error(exc), **context)

    if not _had_provider_error:
        try:
            from services.enrichment.album_art_service import remember_album_art_miss

            remember_album_art_miss(artist, album, discogs_token)
        except Exception:
            pass
    Logger.debug("[ENRICH] album-art pipeline completed without artwork", **context)
    return None


def _fetch_artist_metadata(artist: str) -> dict[str, Any]:
    result: dict[str, Any] = {
        "country": None, "bio": None, "image_url": None,
        "members": None, "members_last_updated": None,
    }
    context = {"artist": artist}

    with _log_section("artist_metadata.database_read", **context):
        with db_session() as session:
            existing = session.execute(
                text(
                    "SELECT country, bio, image_url, members, members_last_updated "
                    "FROM artists WHERE name = :artist"
                ),
                {"artist": artist},
            ).mappings().first()
        if existing:
            result.update(
                country=existing.get("country") or None,
                bio=existing.get("bio") or None,
                image_url=existing.get("image_url") or None,
                members=existing.get("members") or None,
                members_last_updated=existing.get("members_last_updated") or None,
            )

    if result["bio"]:
        Logger.debug("[ENRICH] artist biography lookup skipped", reason="already cached", **context)
    else:
        try:
            bio = _call_with_heartbeat(
                "artist_metadata.biography",
                get_artist_biography,
                artist,
                log_context=context,
            )
            result["bio"] = str(bio) if bio else None
        except Exception as exc:
            Logger.warning("[ENRICH] biography lookup failed", error=_safe_error(exc), **context)

    if result["country"]:
        Logger.debug("[ENRICH] artist country lookup skipped", reason="already cached", **context)
    else:
        try:
            mb_client = get_shared_mb_client()
            country = _call_with_heartbeat(
                "artist_metadata.country",
                mb_client.get_artist_country,
                artist,
                log_context=context,
            )
            result["country"] = str(country) if country else None
        except Exception as exc:
            Logger.warning("[ENRICH] country lookup failed", error=_safe_error(exc), **context)

    if result["image_url"]:
        Logger.debug("[ENRICH] artist image lookup skipped", reason="already cached", **context)
    else:
        try:
            from api_clients.audiodb import get_artist_fanart
            image = _call_with_heartbeat(
                "artist_metadata.image",
                get_artist_fanart,
                artist,
                log_context=context,
            )
            result["image_url"] = str(image) if image else None
        except Exception as exc:
            Logger.warning("[ENRICH] artist image lookup failed", error=_safe_error(exc), **context)

        if not result["image_url"]:
            try:
                from services.enrichment.artist_bio_service import (
                    get_navidrome_artist_info,
                )

                info = _call_with_heartbeat(
                    "artist_metadata.navidrome_image",
                    get_navidrome_artist_info,
                    artist,
                    log_context=context,
                )
                result["image_url"] = str(
                    (info or {}).get("largeImageUrl") or ""
                ) or None
            except Exception as exc:
                Logger.debug(
                    "[ENRICH] Navidrome artist image unavailable",
                    error=_safe_error(exc), **context,
                )

    _members_fresh = False
    if result.get("members") and result.get("members_last_updated"):
        try:
            _updated = datetime.fromisoformat(
                str(result["members_last_updated"]).replace("Z", "+00:00")
            )
            if _updated.tzinfo is None:
                _updated = _updated.replace(tzinfo=timezone.utc)
            _members_fresh = (datetime.now(timezone.utc) - _updated) < timedelta(
                days=max(1, _ARTIST_MEMBERS_TTL_DAYS)
            )
        except Exception:
            _members_fresh = False

    if _members_fresh:
        Logger.debug("[ENRICH] artist members lookup skipped", reason="fresh cache", **context)
    else:
        try:
            members = _call_with_heartbeat(
                "artist_metadata.members",
                _lookup_artist_members,
                artist,
                get_shared_mb_client(),
                log_context=context,
            )
            if members:
                result["members"] = json.dumps(members, ensure_ascii=False)
                result["members_last_updated"] = datetime.now(timezone.utc).isoformat()
            else:
                Logger.debug("[ENRICH] artist members lookup returned nothing", **context)
        except Exception as exc:
            Logger.warning("[ENRICH] artist members lookup failed", error=_safe_error(exc), **context)

    if not any(result.values()):
        Logger.debug("[ENRICH] artist metadata persistence skipped", reason="no values resolved", **context)
    else:
        try:
            with _log_section("artist_metadata.database_write", **context):
                with db_session() as session:
                    session.execute(
                        text("""
                            INSERT INTO artists (id, name, country, bio, image_url, members, members_last_updated)
                            VALUES (:artist, :artist, :country, :bio, :image_url, :members, :members_last_updated)
                            ON CONFLICT (name) DO UPDATE SET
                                country = COALESCE(excluded.country, artists.country),
                                bio = COALESCE(excluded.bio, artists.bio),
                                image_url = COALESCE(excluded.image_url, artists.image_url),
                                members = COALESCE(excluded.members, artists.members),
                                members_last_updated = COALESCE(excluded.members_last_updated, artists.members_last_updated)
                        """),
                        {"artist": artist, **result},
                    )
                    if result.get("country"):
                        session.execute(
                            text(
                                "UPDATE tracks SET artist_country = :country "
                                "WHERE (artist_country IS NULL OR TRIM(artist_country) = '') "
                                "AND (LOWER(TRIM(artist)) = LOWER(:artist) "
                                "OR LOWER(TRIM(artist)) LIKE LOWER(:artist) || ' feat.%' "
                                "OR LOWER(TRIM(artist)) LIKE LOWER(:artist) || ' ft.%')"
                            ),
                            {"country": result["country"], "artist": artist},
                        )
        except Exception as exc:
            Logger.warning("[ENRICH] artist metadata persistence failed", error=_safe_error(exc), **context)

    Logger.debug(
        "[ENRICH] artist metadata result",
        country=result["country"],
        has_bio=bool(result["bio"]),
        has_image=bool(result["image_url"]),
        **context,
    )
    return result


def _read_artist_metadata(artist: str) -> dict[str, Any]:
    result: dict[str, Any] = {
        "country": None, "bio": None, "image_url": None,
        "members": None, "members_last_updated": None,
    }
    try:
        with _log_section("artist_metadata.database_read", **{"artist": artist}):
            with db_session() as session:
                existing = session.execute(
                    text(
                        "SELECT country, bio, image_url, members, members_last_updated "
                        "FROM artists WHERE name = :artist"
                    ),
                    {"artist": artist},
                ).mappings().first()
        if existing:
            result.update(
                country=existing.get("country") or None,
                bio=existing.get("bio") or None,
                image_url=existing.get("image_url") or None,
                members=existing.get("members") or None,
                members_last_updated=existing.get("members_last_updated") or None,
            )
    except Exception as exc:
        Logger.warning(
            "[ENRICH] artist metadata cache read failed",
            artist=artist,
            error=_safe_error(exc),
        )
    return result


def _json_list(raw: Any) -> list[Any]:
    if raw in (None, "", "null"):
        return []
    if isinstance(raw, (list, tuple)):
        return list(raw)
    if isinstance(raw, dict):
        return list(raw.values())
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
        return list(parsed) if isinstance(parsed, (list, tuple)) else []
    except (TypeError, ValueError, json.JSONDecodeError):
        return []


_SIMILAR_ARTIST_CACHE_DAYS = 90


def _read_similar_artists(artist: str) -> dict[str, Any]:
    out: dict[str, Any] = {"lastfm": None, "listenbrainz": None, "last_updated": None}
    try:
        with db_session() as session:
            cached = session.execute(
                text("""
                    SELECT similar_artists_lastfm,
                           similar_artists_listenbrainz,
                           similar_artists_last_updated
                    FROM artists WHERE name = :artist
                """),
                {"artist": artist},
            ).mappings().first()
        if cached:
            lf_raw = row_get(cached, "similar_artists_lastfm")
            lb_raw = row_get(cached, "similar_artists_listenbrainz")
            out["lastfm"] = _json_list(lf_raw) if lf_raw is not None else None
            out["listenbrainz"] = _json_list(lb_raw) if lb_raw is not None else None
            ts_raw = row_get(cached, "similar_artists_last_updated")
            if ts_raw:
                try:
                    ts = (
                        ts_raw
                        if isinstance(ts_raw, datetime)
                        else datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00"))
                    )
                    out["last_updated"] = ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
                except (TypeError, ValueError):
                    Logger.warning(
                        "[ENRICH] invalid similar-artist cache timestamp",
                        timestamp=str(ts_raw),
                        artist=artist,
                    )
    except Exception as exc:
        Logger.warning(
            "[ENRICH] similar-artist cache read failed",
            error=_safe_error(exc),
            artist=artist,
        )
    return out


def refresh_similar_artists(artist: str, options: dict[str, Any]) -> dict[str, list[Any]]:
    result: dict[str, list[Any]] = {"lastfm": [], "listenbrainz": []}
    context = {"artist": artist}

    if options.get("singles_only") or options.get("singles_with_missing_popularity"):
        Logger.debug("[ENRICH] similar artists skipped", reason="singles pass", **context)
        return result

    try:
        cached = _read_similar_artists(artist)
        cache_fresh = bool(
            cached.get("last_updated")
            and (datetime.now(timezone.utc) - cached["last_updated"]).days < _SIMILAR_ARTIST_CACHE_DAYS
        )
        lastfm_fresh = cache_fresh and cached["lastfm"] is not None
        listenbrainz_fresh = cache_fresh and cached["listenbrainz"] is not None
        if lastfm_fresh and listenbrainz_fresh:
            return {"lastfm": cached["lastfm"] or [], "listenbrainz": cached["listenbrainz"] or []}

        from helpers.config_helpers import get_config
        config = get_config()

        lastfm_checked = lastfm_fresh
        listenbrainz_checked = listenbrainz_fresh
        lastfm_list = list(cached["lastfm"] or [])
        lb_list = list(cached["listenbrainz"] or [])

        if not lastfm_fresh:
            lastfm_config = config.get("api_integrations", {}).get("lastfm", {})
            if lastfm_config.get("enabled") and lastfm_config.get("api_key"):
                try:
                    from api_clients.lastfm import LastFmClient
                    similar = _call_with_heartbeat(
                        "similar_artists.lastfm",
                        LastFmClient(lastfm_config["api_key"]).get_similar_artists,
                        artist,
                        limit=10,
                        log_context=context,
                    ) or []
                    lastfm_list = [
                        str(item.get("name"))
                        for item in similar
                        if isinstance(item, dict) and item.get("name")
                    ]
                    lastfm_checked = True
                except Exception as exc:
                    Logger.warning("[ENRICH] Last.fm similar artists failed", error=_safe_error(exc), **context)

        if not listenbrainz_fresh:
            try:
                artist_mbid: str | None = None
                with _log_section("similar_artists.musicbrainz_id_read", **context):
                    with db_session() as session:
                        row = session.execute(
                            text(
                                "SELECT NULLIF(TRIM(musicbrainz_artistid), '') AS mbid "
                                "FROM tracks "
                                "WHERE LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = LOWER(:artist) "
                                "AND COALESCE(NULLIF(TRIM(musicbrainz_artistid), ''), '') <> '' "
                                "LIMIT 1"
                            ),
                            {"artist": artist},
                        ).mappings().first()
                    if row:
                        artist_mbid = row_get(row, "mbid")

                if not artist_mbid:
                    from services.enrichment.musicbrainz_persistence_service import lookup_and_save_artist_mbid
                    artist_mbid = _call_with_heartbeat(
                        "similar_artists.musicbrainz_id_lookup",
                        lookup_and_save_artist_mbid,
                        artist,
                        None,
                        log_context=context,
                    )

                if artist_mbid:
                    from api_clients.listenbrainz import ListenBrainzClient
                    lb_similar = _call_with_heartbeat(
                        "similar_artists.listenbrainz",
                        ListenBrainzClient().get_similar_artists,
                        artist_mbid,
                        limit=10,
                        log_context={**context, "artist_mbid": artist_mbid},
                    ) or []
                    lb_list = [
                        str(item.get("name"))
                        for item in lb_similar
                        if isinstance(item, dict) and item.get("name")
                    ]
                    listenbrainz_checked = True
            except Exception as exc:
                Logger.warning("[ENRICH] ListenBrainz similar artists failed", error=_safe_error(exc), **context)

        result = {"lastfm": lastfm_list, "listenbrainz": lb_list}
        if lastfm_checked or listenbrainz_checked:
            try:
                with _log_section("similar_artists.cache_write", **context):
                    with db_session() as session:
                        session.execute(
                            text("""
                                INSERT INTO artists (
                                    id, name, similar_artists_lastfm,
                                    similar_artists_listenbrainz,
                                    similar_artists_last_updated
                                )
                                VALUES (:artist, :artist, :lf, :lb, :updated)
                                ON CONFLICT (name) DO UPDATE SET
                                    similar_artists_lastfm = :lf,
                                    similar_artists_listenbrainz = :lb,
                                    similar_artists_last_updated = :updated
                            """),
                            {
                                "artist": artist,
                                "lf": (
                                    json.dumps(lastfm_list, ensure_ascii=False)
                                    if lastfm_checked
                                    else (json.dumps(cached["lastfm"], ensure_ascii=False) if cached["lastfm"] is not None else None)
                                ),
                                "lb": (
                                    json.dumps(lb_list, ensure_ascii=False)
                                    if listenbrainz_checked
                                    else (json.dumps(cached["listenbrainz"], ensure_ascii=False) if cached["listenbrainz"] is not None else None)
                                ),
                                "updated": datetime.now(timezone.utc).isoformat(),
                            },
                        )
            except Exception as exc:
                Logger.warning("[ENRICH] similar-artist cache persistence failed", error=_safe_error(exc), **context)
    except Exception as exc:
        Logger.exception("[ENRICH] similar artists pipeline failed", error=_safe_error(exc), **context)

    return result


_DISCOGS_ID_CACHE_MAX = 2000
_discogs_artist_id_cache: "OrderedDict[str, str]" = OrderedDict()
_discogs_artist_id_lock = threading.Lock()


def clear_stage_caches() -> None:
    with _discogs_artist_id_lock:
        _discogs_artist_id_cache.clear()


def _fetch_discogs_artist_id(artist: str, options: dict[str, Any]) -> None:
    context = {"artist": artist}
    if options.get("singles_only") or options.get("singles_with_missing_popularity"):
        return
    if artist.casefold().strip() in _COMPILATION_ARTISTS:
        return

    try:
        from helpers.config_helpers import get_config
        discogs_config = get_config().get("api_integrations", {}).get("discogs", {})
        token = str(discogs_config.get("token") or "")
        if not discogs_config.get("enabled") or token.casefold() in {
            "", "your_discogs_token", "your_token", "placeholder"
        }:
            return

        cache_key = artist.casefold().strip()
        with _discogs_artist_id_lock:
            discogs_artist_id = _discogs_artist_id_cache.get(cache_key, "")
            if cache_key in _discogs_artist_id_cache:
                _discogs_artist_id_cache.move_to_end(cache_key)

        if not discogs_artist_id:
            from api_clients.discogs_http import DiscogsHttpClient
            _artist_albums: list[str] = []
            try:
                with db_session() as session:
                    _rows = session.execute(
                        text(
                            "SELECT DISTINCT album FROM tracks "
                            "WHERE LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = LOWER(:artist) "
                            "AND album IS NOT NULL AND TRIM(album) <> ''"
                        ),
                        {"artist": artist},
                    ).fetchall()
                _artist_albums = [str(row[0]).strip() for row in _rows if row and row[0]]
            except Exception as exc:
                Logger.debug("[ENRICH] Discogs artist albums probe failed", error=str(exc), **context)

            value = _call_with_heartbeat(
                "artist_id.discogs.lookup",
                DiscogsHttpClient(token=token).get_artist_id,
                artist,
                _artist_albums,
                log_context=context,
            )
            discogs_artist_id = str(value or "").strip()
            with _discogs_artist_id_lock:
                _discogs_artist_id_cache[cache_key] = discogs_artist_id
                _discogs_artist_id_cache.move_to_end(cache_key)
                while len(_discogs_artist_id_cache) > _DISCOGS_ID_CACHE_MAX:
                    _discogs_artist_id_cache.popitem(last=False)

        if not discogs_artist_id:
            return

        with _log_section("artist_id.discogs.persist", **context):
            with db_session() as session:
                result = session.execute(
                    text(
                        "UPDATE tracks SET discogs_artist_id = :did "
                        "WHERE LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = LOWER(:artist) "
                        "AND (discogs_artist_id IS NULL OR TRIM(CAST(discogs_artist_id AS TEXT)) = '')"
                    ),
                    {"did": discogs_artist_id, "artist": artist},
                )
                rowcount = result.rowcount

        _persist_artist_external_ids(artist, discogs_id=discogs_artist_id)
    except Exception as exc:
        Logger.exception("[ENRICH] Discogs artist ID lookup failed", error=_safe_error(exc), **context)


_VA_ALBUM_ARTIST_MBID = "89ad4ac3-39f7-470e-963a-56509c546377"


def _fetch_musicbrainz_artist_id(
    artist: str,
    album_tracks: list[dict[str, Any]] | None = None,
) -> None:
    """Resolve and persist the MusicBrainz album-artist identity for *artist*.

    The scan completeness gate now requires `musicbrainz_albumartistid`, so a
    missing value is filled here even when every track already has track-artist
    or release IDs. A completed lookup stamps `album_artist_mbid_checked_at`
    (including a confirmed miss) while a provider outage leaves it unset for the
    next scan.
    """
    artist_name = str(artist or "").strip()
    if not artist_name:
        return
    context = {"artist": artist_name}

    def _clean_id(value: Any) -> str:
        result = str(value or "").strip()
        return result if len(result) >= 8 else ""

    if album_tracks and all(
        isinstance(track, dict)
        and _clean_id(track.get("musicbrainz_albumartistid"))
        and str(track.get("album_artist_mbid_checked_at") or "").strip()
        for track in album_tracks
    ):
        return
    try:
        _drops_before = 0
        try:
            from api_clients.musicbrainz_http import (
                circuit_drop_count as _mb_drops,
                circuit_remaining_seconds as _mb_remaining,
            )

            _drops_before = int(_mb_drops() or 0)
        except Exception:
            _mb_drops = lambda: 0  # type: ignore[assignment]
            _mb_remaining = lambda: 0.0  # type: ignore[assignment]

        with _log_section("artist_id.musicbrainz.database_read", **context):
            with db_session() as session:
                rows = [
                    dict(r)
                    for r in session.execute(
                        text(
                            "SELECT CAST(id AS TEXT) AS id, artist, album_artist, "
                            "musicbrainz_artistid, musicbrainz_albumartistid, "
                            "album_artist_mbid_checked_at "
                            "FROM tracks "
                            "WHERE LOWER(COALESCE(NULLIF(album_artist, ''), artist)) "
                            "      = LOWER(:artist)"
                        ),
                        {"artist": artist_name},
                    ).mappings().all()
                ]
        if not rows:
            return

        existing_album_artist_id = next(
            (_clean_id(r.get("musicbrainz_albumartistid")) for r in rows if _clean_id(r.get("musicbrainz_albumartistid"))),
            "",
        )
        existing_artist_id = next(
            (
                _clean_id(r.get("musicbrainz_artistid"))
                for r in rows
                if str(r.get("artist") or "").strip().casefold()
                == artist_name.casefold()
                and _clean_id(r.get("musicbrainz_artistid"))
            ),
            "",
        )
        mbid = existing_album_artist_id or existing_artist_id
        identifier = artist_name.casefold().strip()
        provider_outage = False
        if not mbid:
            if identifier in {"various artists", "various", "va", "v/a"}:
                mbid = _VA_ALBUM_ARTIST_MBID
            elif identifier in _COMPILATION_ARTISTS:
                # Placeholder compilation names have no canonical MB artist.
                mbid = ""
            else:
                from services.enrichment.musicbrainz_persistence_service import (
                    lookup_and_save_artist_mbid,
                )

                mbid = _call_with_heartbeat(
                    "artist_id.musicbrainz.lookup_and_persist",
                    lookup_and_save_artist_mbid,
                    artist_name,
                    None,
                    log_context=context,
                ) or ""
                try:
                    provider_outage = bool(
                        int(_mb_drops() or 0) > _drops_before
                        or float(_mb_remaining() or 0.0) > 0.0
                    )
                except Exception:
                    provider_outage = False

        checked_now = datetime.now(timezone.utc)
        if not provider_outage:
            try:
                def _id_chunks(targets: list[dict[str, Any]], size: int = 1000):
                    for start in range(0, len(targets), size):
                        yield targets[start:start + size]

                album_mbid_targets = [
                    {"mbid": mbid, "id": str(r.get("id") or "")}
                    for r in rows
                    if mbid
                    and str(r.get("id") or "").strip()
                    and not _clean_id(r.get("musicbrainz_albumartistid"))
                ]
                artist_mbid_targets = [
                    {"mbid": mbid, "id": str(r.get("id") or "")}
                    for r in rows
                    if mbid
                    and str(r.get("id") or "").strip()
                    and str(r.get("artist") or "").strip().casefold()
                    == artist_name.casefold()
                    and not _clean_id(r.get("musicbrainz_artistid"))
                ]
                stamp_targets = [
                    {"now": checked_now, "id": str(r.get("id") or "")}
                    for r in rows
                    if str(r.get("id") or "").strip()
                    and not str(r.get("album_artist_mbid_checked_at") or "").strip()
                ]
                with db_session() as session:
                    for chunk in _id_chunks(album_mbid_targets):
                        session.execute(
                            text(
                                "UPDATE tracks SET musicbrainz_albumartistid = :mbid "
                                "WHERE CAST(id AS TEXT) = :id "
                                "  AND (musicbrainz_albumartistid IS NULL "
                                "       OR TRIM(musicbrainz_albumartistid) = '')"
                            ),
                            chunk,
                        )
                    for chunk in _id_chunks(artist_mbid_targets):
                        session.execute(
                            text(
                                "UPDATE tracks SET musicbrainz_artistid = :mbid "
                                "WHERE CAST(id AS TEXT) = :id "
                                "  AND (musicbrainz_artistid IS NULL "
                                "       OR TRIM(musicbrainz_artistid) = '')"
                            ),
                            chunk,
                        )
                    for chunk in _id_chunks(stamp_targets):
                        session.execute(
                            text(
                                "UPDATE tracks SET album_artist_mbid_checked_at = :now "
                                "WHERE CAST(id AS TEXT) = :id"
                            ),
                            chunk,
                        )
                    session.commit()
            except Exception as exc:
                Logger.debug(
                    "Album artist MBID persist failed",
                    artist=artist_name,
                    error=str(exc),
                )
            for track in album_tracks or []:
                if not isinstance(track, dict):
                    continue
                row_artist = str(
                    track.get("album_artist") or track.get("artist") or ""
                ).strip()
                if row_artist.casefold() != artist_name.casefold():
                    continue
                if mbid and not str(track.get("musicbrainz_albumartistid") or "").strip():
                    track["musicbrainz_albumartistid"] = mbid
                if (
                    mbid
                    and str(track.get("artist") or "").strip().casefold()
                    == artist_name.casefold()
                    and not str(track.get("musicbrainz_artistid") or "").strip()
                ):
                    track["musicbrainz_artistid"] = mbid
                track["album_artist_mbid_checked_at"] = checked_now
        if mbid:
            _persist_artist_external_ids(artist_name, mbid=str(mbid))
    except Exception as exc:
        Logger.exception("[ENRICH] MusicBrainz artist ID lookup failed", error=_safe_error(exc), **context)


_EXTERNAL_GENRES_CACHE: "OrderedDict[str, tuple[float, dict[str, list[str]]]]" = OrderedDict()
_EXTERNAL_GENRES_LOCK = threading.Lock()
_EXTERNAL_GENRES_TTL_SECONDS = 6 * 60 * 60
_EXTERNAL_GENRES_MAX = 2000
_SHARED_WIKIDATA_CLIENT = None
_SHARED_WIKIDATA_LOCK = threading.Lock()


def _get_shared_wikidata_client():
    global _SHARED_WIKIDATA_CLIENT
    with _SHARED_WIKIDATA_LOCK:
        if _SHARED_WIKIDATA_CLIENT is None:
            from api_clients.wikidata_http import WikidataHttpClient

            _SHARED_WIKIDATA_CLIENT = WikidataHttpClient()
        return _SHARED_WIKIDATA_CLIENT


def _fetch_external_genres(artist: str) -> dict[str, list[str]]:
    context = {"artist": artist}
    cache_key = str(artist or "").casefold().strip()
    now = time.monotonic()
    if cache_key:
        with _EXTERNAL_GENRES_LOCK:
            cached = _EXTERNAL_GENRES_CACHE.get(cache_key)
            if cached is not None:
                ts, value = cached
                if now - ts < _EXTERNAL_GENRES_TTL_SECONDS:
                    _EXTERNAL_GENRES_CACHE.move_to_end(cache_key)
                    return {k: list(v) for k, v in value.items()}
                _EXTERNAL_GENRES_CACHE.pop(cache_key, None)
    results: dict[str, list[str]] = {}
    _had_error = False

    try:
        from api_clients.audiodb import get_audiodb_genres
        adb_genres = _call_with_heartbeat(
            "external_genres.audiodb",
            get_audiodb_genres,
            artist,
            log_context=context,
        )
        if adb_genres:
            results["audiodb_genres"] = adb_genres
    except Exception as exc:
        _had_error = True
        Logger.warning("[ENRICH] AudioDB genres failed", error=_safe_error(exc), **context)

    try:
        artist_mbid: str | None = None
        with _log_section("external_genres.wikidata.mbid_read", **context):
            with db_session() as session:
                row = session.execute(
                    text(
                        "SELECT NULLIF(TRIM(musicbrainz_artistid), '') AS mbid "
                        "FROM tracks "
                        "WHERE LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = LOWER(:artist) "
                        "AND COALESCE(NULLIF(TRIM(musicbrainz_artistid), ''), '') <> '' "
                        "LIMIT 1"
                    ),
                    {"artist": artist},
                ).mappings().first()
            if row:
                artist_mbid = row_get(row, "mbid")

        if artist_mbid:
            wd_client = _get_shared_wikidata_client()
            qid = _call_with_heartbeat(
                "external_genres.wikidata.qid_lookup",
                wd_client.get_qid_by_musicbrainz_id,
                str(artist_mbid),
                log_context=context,
            )
            if qid:
                entity_data = _call_with_heartbeat(
                    "external_genres.wikidata.entity_fetch",
                    wd_client.get_entity,
                    str(qid),
                    log_context=context,
                )
                
                genre_qids = []
                claims = entity_data.get("claims", {})
                if "P136" in claims:
                    for statement in claims["P136"]:
                        datavalue = statement.get("mainsnak", {}).get("datavalue", {})
                        if datavalue.get("type") == "wikibase-entityid":
                            genre_qids.append(datavalue.get("value", {}).get("id"))
                
                if genre_qids:
                    genre_qids = [g for g in genre_qids if g]
                    resolved_entities = _call_with_heartbeat(
                        "external_genres.wikidata.label_resolve",
                        wd_client.get_entities,
                        genre_qids,
                        log_context=context,
                    )
                    
                    wikidata_genres = []
                    for g_qid in genre_qids:
                        g_ent = resolved_entities.get(g_qid, {})
                        labels = g_ent.get("labels", {})
                        en_label = labels.get("en", {}).get("value")
                        if en_label:
                            wikidata_genres.append(en_label)
                    
                    if wikidata_genres:
                        results["wikidata_genres"] = wikidata_genres
    except Exception as exc:
        _had_error = True
        Logger.warning("[ENRICH] Wikidata genres failed", error=_safe_error(exc), **context)

    if cache_key and not _had_error:
        with _EXTERNAL_GENRES_LOCK:
            _EXTERNAL_GENRES_CACHE[cache_key] = (
                time.monotonic(),
                {k: list(v) for k, v in results.items()},
            )
            _EXTERNAL_GENRES_CACHE.move_to_end(cache_key)
            while len(_EXTERNAL_GENRES_CACHE) > _EXTERNAL_GENRES_MAX:
                try:
                    _EXTERNAL_GENRES_CACHE.popitem(last=False)
                except KeyError:
                    break
    return results


_VA_ARTIST_MARKERS = frozenset({
    "various artists", "various artist", "various", "va", "v/a",
})


def _is_various_artists_compilation(
    artist: str,
    album_artist: str | None,
    album: str = "",
    tracks: list[dict[str, Any]] | None = None,
) -> bool:
    names = {
        (artist or "").casefold().strip(),
        (album_artist or "").casefold().strip(),
    }
    if names & _VA_ARTIST_MARKERS:
        return True

    if not tracks:
        return False

    try:
        return classify_compilation_category(
            artist or "", album or "", tracks, album_artist=album_artist
        ) == "va"
    except Exception as exc:
        Logger.debug(
            "[ENRICH] VA compilation classification failed",
            artist=artist,
            album=album,
            error=_safe_error(exc),
        )
        return False


def _compilation_tracklist_guard_config() -> tuple[bool, float]:
    try:
        from helpers.config_helpers import get_config

        block = (get_config() or {}).get("single_detection") or {}
        if not isinstance(block, dict):
            return True, 0.6
        enabled = bool(block.get("compilation_tracklist_guard", True))
        raw_floor = block.get("compilation_tracklist_floor", 0.6)
        try:
            floor = float(raw_floor)
        except (TypeError, ValueError):
            floor = 0.6
        if not 0.0 < floor <= 1.0:
            floor = 0.6
        return enabled, floor
    except Exception as exc:
        Logger.debug("[ENRICH] tracklist guard config read failed", error=_safe_error(exc))
        return True, 0.6


def _tracklist_corroborates_release_group(
    artist: str,
    album: str,
    album_artist: str | None,
    tracks: list[dict[str, Any]],
    release_group_mbid: str,
    context: dict[str, Any],
) -> bool:
    enabled, floor = _compilation_tracklist_guard_config()
    if not enabled:
        return True

    if not tracks:
        return True

    from services.enrichment.musicbrainz_service import (
        release_group_tracklist_verdict,
    )

    try:
        passed, similarity, state = _call_with_heartbeat(
            "album_type.tracklist_corroboration",
            release_group_tracklist_verdict,
            release_group_mbid,
            tracks,
            floor,
            artist,
            album,
            log_context=context,
        )
    except Exception as exc:
        # ⚠️ A GUARD THAT COULD NOT RUN IS NOT A MISMATCH.
        #
        # Under a MusicBrainz 503 burst (or the call timing out on its budget)
        # this raised and rejected the match — the album stayed unbound and was
        # re-checked on every later scan. The name match already cleared the
        # search-score gate, so an unverifiable tracklist leaves it standing.
        Logger.warning(
            "[ENRICH] tracklist guard could not run — keeping the name match",
            release_group_mbid=release_group_mbid,
            error=_safe_error(exc),
            **context,
        )
        return True

    if passed is None:
        # The tracklist could not be READ (provider outage) — unknown, not a
        # mismatch. Refusing the binding here is what left albums unbound and
        # re-checked for as long as the 503s lasted.
        Logger.warning(
            "[ENRICH] MusicBrainz tracklist unavailable — keeping the name match",
            release_group_mbid=release_group_mbid,
            check_state=state,
            **context,
        )
        return True

    if passed:
        return True

    Logger.warning(
        "[ENRICH] MusicBrainz release-group rejected by tracklist check",
        reason=(
            "the album matched MusicBrainz by name alone, but its tracklist "
            "does not resemble the local album — refusing to bind the "
            "release-group/release MBID or adopt its album type"
        ),
        release_group_mbid=release_group_mbid,
        tracklist_similarity=round(float(similarity), 3),
        tracklist_floor=floor,
        local_track_count=len(tracks),
        **context,
    )
    return False


def _stored_release_group_mbid(tracks: list[dict[str, Any]] | None) -> str:
    values = {
        str(t.get("musicbrainz_releasegroupid") or "").strip()
        for t in tracks or []
        if str(t.get("musicbrainz_releasegroupid") or "").strip()
    }
    return next(iter(values)) if len(values) == 1 else ""


def _stored_release_group_disambiguation(
    tracks: list[dict[str, Any]] | None,
) -> str:
    values = {
        str(t.get("release_group_disambiguation") or "").strip()
        for t in tracks or []
        if str(t.get("release_group_disambiguation") or "").strip()
    }
    return next(iter(values)) if len(values) == 1 else ""


def _local_album_year_hint(tracks: list[dict[str, Any]] | None) -> int | None:
    for key in ("originalyear", "year", "release_year", "releasedate"):
        years: list[int] = []
        for track in tracks or []:
            raw = str(track.get(key) or "").strip()
            if len(raw) >= 4 and raw[:4].isdigit():
                years.append(int(raw[:4]))
            elif raw.isdigit() and len(raw) == 4:
                years.append(int(raw))
        if years:
            return Counter(years).most_common(1)[0][0]
    return None


def _local_album_disambiguation_hints(
    tracks: list[dict[str, Any]] | None, album: str
) -> list[str]:
    album_key = str(album or "").strip().casefold()
    hints: list[str] = []

    def _add(value: Any) -> None:
        text_value = str(value or "").strip()
        if text_value and text_value.casefold() != album_key:
            if text_value.casefold() not in {h.casefold() for h in hints}:
                hints.append(text_value)

    for track in tracks or []:
        for key in (
            "release_group_disambiguation",
            "albumversion",
            "release_title",
        ):
            _add(track.get(key))
    # A title that already carries "(Blue Album)" also names its release group.
    for match in re.finditer(r"\(([^()]+)\)", str(album or "")):
        candidate = match.group(1).strip()
        if candidate and not re.fullmatch(r"\d{4}", candidate):
            _add(candidate)
    return hints


def _stored_release_group_is_ambiguous(
    artist: str,
    album: str,
    tracks: list[dict[str, Any]] | None,
    stored_rg: str,
) -> bool:
    """True when one stored release-group id spans several releases.

    A single album title like "Weezer" was matched once and then fanned out to
    every row with that artist+album, gluing all the albums onto one release
    group. Resolving again with the local year/count/subtitle separates them.
    """
    if not stored_rg:
        return False
    try:
        release_ids = {
            str(
                t.get("musicbrainz_album_mbid")
                or t.get("musicbrainz_albumid")
                or ""
            ).strip().casefold()
            for t in tracks or []
        } - {""}
        if len(release_ids) > 1:
            return True
        album_key = str(album or "").strip().casefold()
        subtitles = {
            str(
                t.get("albumversion")
                or t.get("release_group_disambiguation")
                or t.get("release_title")
                or ""
            ).strip().casefold()
            for t in tracks or []
        } - {"", album_key}
        if len(subtitles) > 1:
            return True
    except Exception:
        pass
    try:
        with db_session() as session:
            row = session.execute(
                text(
                    "SELECT COUNT(DISTINCT COALESCE("
                    "NULLIF(TRIM(musicbrainz_album_mbid), ''), "
                    "NULLIF(TRIM(musicbrainz_albumid), ''))), "
                    "COUNT(DISTINCT NULLIF(TRIM(COALESCE("
                    "NULLIF(TRIM(albumversion), ''), "
                    "NULLIF(TRIM(release_group_disambiguation), ''), "
                    "NULLIF(TRIM(release_title), ''))), '')) "
                    "FROM tracks "
                    "WHERE LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = LOWER(:artist) "
                    "  AND LOWER(album) = LOWER(:album) "
                    "  AND LOWER(TRIM(COALESCE(musicbrainz_releasegroupid, ''))) = LOWER(:rg)"
                ),
                {"artist": artist, "album": album, "rg": stored_rg},
            ).first()
        if not row:
            return False
        release_count = int(row[0] or 0)
        version_count = int(row[1] or 0) if len(row) > 1 else 0
        return release_count > 1 or version_count > 1
    except Exception:
        return False


def _mark_tracks_release_group_disambiguation(
    tracks: list[dict[str, Any]] | None, disambiguation: str
) -> None:
    value = str(disambiguation or "").strip()
    if not value:
        return
    for track in tracks or []:
        if isinstance(track, dict):
            track["release_group_disambiguation"] = value


def _release_group_from_stored_release(
    tracks: list[dict[str, Any]] | None,
    context: dict[str, Any],
) -> tuple[None, str | None]:
    release_mbid = next(
        (
            str(t.get("musicbrainz_album_mbid") or "").strip()
            for t in tracks or []
            if str(t.get("musicbrainz_album_mbid") or "").strip()
        ),
        "",
    )
    if not release_mbid:
        return None, None
    try:
        from services.enrichment.musicbrainz_service import (
            fetch_musicbrainz_release_metadata,
        )

        release = _call_with_heartbeat(
            "album_type.musicbrainz.release_metadata",
            fetch_musicbrainz_release_metadata,
            release_mbid,
            log_context=context,
        ) or {}
        release_group_mbid = str(release.get("release_group_mbid") or "").strip()
        _mark_tracks_release_group_disambiguation(
            tracks, str(release.get("release_group_disambiguation") or "")
        )

        _release_tracks = sum(
            len(medium.get("tracks") or [])
            for medium in (release.get("media") or [])
            if isinstance(medium, dict)
        )
        _local_tracks = len([t for t in tracks or [] if str(t.get("title") or "").strip()])
        if _release_tracks and _local_tracks and _release_tracks * 2 < _local_tracks:
            return None, None
    except Exception as exc:
        return None, None
    if not release_group_mbid:
        return None, None
    return None, release_group_mbid


def _lookup_musicbrainz_album_type(
    artist: str,
    album: str,
    album_artist: str | None = None,
    tracks: list[dict[str, Any]] | None = None,
) -> tuple[str | None, str | None]:
    clean_album = _sanitize_release_name(album)
    context = {"artist": artist, "album": album, "query_album": clean_album}
    local_track_count = len(
        [t for t in tracks or [] if str(t.get("title") or "").strip()]
    )

    try:
        stored_type = _rich_stored_album_type(_stored_album_type(tracks))
        stored_rg = _stored_release_group_mbid(tracks)
        # ⚠️ A stored EP/Single binding on an ALBUM-SIZED local release is
        # suspect (the reported "The Unauthorized Biography of Reinhold
        # Messner": 11 tracks, stored as the same-named EP release group).
        # Re-resolve instead of trusting it forever.
        stored_primary = normalize_primary_release_type(stored_type or "")
        if (
            stored_type
            and stored_rg
            and not (
                local_track_count > _ALBUM_SIZED_MIN_TRACKS
                and stored_primary in {"ep", "single"}
            )
            and not _stored_release_group_is_ambiguous(
                artist, album, tracks, stored_rg
            )
        ):
            return stored_type, stored_rg
    except Exception:
        pass

    try:
        service = get_shared_mb_service()
        local_year = _local_album_year_hint(tracks)
        local_hints = _local_album_disambiguation_hints(tracks, album)
        try:
            matches = _call_with_heartbeat(
                "album_type.musicbrainz.release_group_search",
                service.search_releasegroup_matches,
                artist,
                clean_album,
                limit=5,
                expected_track_count=local_track_count or None,
                expected_year=local_year,
                disambiguation_hints=local_hints,
                log_context=context,
            ) or []
        except TypeError:
            matches = _call_with_heartbeat(
                "album_type.musicbrainz.release_group_search",
                service.search_releasegroup_matches,
                artist,
                clean_album,
                limit=5,
                log_context=context,
            ) or []
        if not matches:
            Logger.debug(
                "MusicBrainz album type had no matches",
                **context,
            )
            return _release_group_from_stored_release(tracks, context)

        best = matches[0] if isinstance(matches[0], dict) else {}
        score = float(best.get("match_score") or 0)

        # ⭐ Album-sized local release: never bind it to an EP/Single release
        # group when an Album candidate of the same name is available.
        if (
            local_track_count > _ALBUM_SIZED_MIN_TRACKS
            and str(best.get("primary_type") or "").casefold() in {"ep", "single"}
        ):
            for _candidate in matches:
                if not isinstance(_candidate, dict):
                    continue
                if str(_candidate.get("primary_type") or "").casefold() != "album":
                    continue
                _candidate_score = float(_candidate.get("match_score") or 0)
                if _candidate_score < 0.6:
                    continue
                best = _candidate
                score = _candidate_score
                Logger.debug(
                    "[ENRICH] Preferring the Album release group over an "
                    "EP/Single match for an album-sized local release",
                    local_track_count=local_track_count,
                    **context,
                )
                break

        stored_rg = _stored_release_group_mbid(tracks)
        if score < 0.6 and stored_rg:
            for _candidate in matches:
                if isinstance(_candidate, dict) and str(_candidate.get("id") or "").strip() == stored_rg:
                    best = _candidate
                    score = 1.0
                    break

        if score < 0.6:
            Logger.debug(
                "MusicBrainz album type match rejected",
                score=score,
                **context,
            )
            return _release_group_from_stored_release(tracks, context)

        # ⭐ THE TRACKLIST CONFIRMS THE RELEASE GROUP — FOR EVERY ALBUM, NOT
        # ONLY VARIOUS-ARTISTS COMPILATIONS.
        #
        # This guard used to run only when ``_is_various_artists_compilation``
        # matched (a VA credit gets a free 0.4 on the artist half of the search
        # score, so name-alone was clearly too weak there). A normal album had
        # NO tracklist check at all: a name match >= 0.6 bound the release group
        # and ``_persist_album_type_to_tracks`` then fanned its release-group /
        # release MBID onto EVERY local row — even rows that are not on that
        # release.
        #
        # The check needs the release's tracks, and it does NOT cost a second
        # fetch: ``release_group_tracklist_passes`` reads the release through
        # ``fetch_musicbrainz_release_metadata`` / ``get_release``, the SAME
        # cached payload the rest of the album metadata (the release snapshot,
        # the tracklist pass) resolves moments later.
        candidate_mbid = str(best.get("id") or "").strip()
        if not candidate_mbid or not _tracklist_corroborates_release_group(
            artist, album, album_artist, tracks or [], candidate_mbid, context
        ):
            return None, None

        primary = str(best.get("primary_type") or "").casefold()
        release_group_mbid = str(best.get("id") or "").strip() or None
        _mark_tracks_release_group_disambiguation(
            tracks, str(best.get("disambiguation") or "")
        )
        secondary = {
            str(value).casefold()
            for value in (best.get("secondary_types") or [])
            if value
        }

        _SECONDARY_ORDER: tuple[tuple[str, str], ...] = (
            ("compilation", "compilation"),
            ("soundtrack", "soundtrack"),
            ("live", "live"),
            ("acoustic", "acoustic"),
            ("unplugged", "acoustic"),
            ("remix", "remix"),
            ("spokenword", "spokenword"),
            ("demo", "demo"),
            ("score", "score"),
        )

        matched_secondary = next(
            (label for mb_type, label in _SECONDARY_ORDER if mb_type in secondary),
            "",
        )

        if primary in {"single", "ep"}:
            resolved: str | None = (
                f"{primary}+{matched_secondary}" if matched_secondary else primary
            )
        elif matched_secondary:
            resolved = f"album+{matched_secondary}"
        else:
            resolved = primary if primary in {"single", "ep"} else "album"

        return resolved, release_group_mbid
    except Exception:
        return None, None


def _stamp_album_lookup_checked(
    tracks: list[dict[str, Any]] | None,
    *,
    checked_at: Any = None,
) -> None:
    """Persist the confirmed album-type/release-group lookup timestamp."""
    from datetime import datetime, timezone

    now = checked_at or datetime.now(timezone.utc)
    ids: list[str] = []
    for track in tracks or []:
        if not isinstance(track, dict):
            continue
        track_id = str(track.get("id") or "").strip()
        if track_id:
            ids.append(track_id)
        track["musicbrainz_albumtype_checked_at"] = now
        track["release_group_checked_at"] = now
    if not ids:
        return
    try:
        from db.repositories.metadata import stamp_album_type_lookup_checked

        stamp_album_type_lookup_checked(ids, checked_at=now)
    except Exception as exc:
        logger.debug("Album type lookup stamp persist failed", error=str(exc))


def _resolve_album_type(
    artist: str,
    album: str,
    album_artist: str | None,
    spotify_type: str | None,
    tracks: list[dict[str, Any]],
) -> tuple[str, str | None, str | None, str | None]:
    context = {"artist": artist, "album": album}
    effective_stored = spotify_type or _stored_album_type(tracks)
    detected = _detect_album_type(artist, album, album_artist, effective_stored)
    _title_ep_marker = _album_title_has_ep_marker(album)

    try:
        from services.metadata.album_lookup_skip_service import album_lookup_skip
        _skip_album_lookup = album_lookup_skip(artist, album)
    except Exception:
        _skip_album_lookup = False
    if _skip_album_lookup:
        return detected, None, None, None

    try:
        from api_clients.musicbrainz_http import (
            circuit_drop_count as _mb_drops,
            circuit_remaining_seconds as _mb_remaining,
        )

        _drops_before = int(_mb_drops() or 0)
    except Exception:
        _mb_drops = lambda: 0  # type: ignore[assignment]
        _mb_remaining = lambda: 0.0  # type: ignore[assignment]
        _drops_before = 0

    mb_type, release_group_mbid = _lookup_musicbrainz_album_type(
        artist, album, album_artist, tracks
    )
    try:
        _provider_outage = (
            int(_mb_drops() or 0) > _drops_before
            or float(_mb_remaining() or 0.0) > 0.0
        )
    except Exception:
        _provider_outage = False
    if not _provider_outage or mb_type:
        # A confirmed lookup that found no type/group is terminal for the
        # completeness gate; an outage leaves the stamp untouched to retry —
        # unless this lookup actually resolved a type despite the circuit being
        # busy, which IS a completed lookup.
        _stamp_album_lookup_checked(tracks)
    original_mb_type = mb_type

    if mb_type:
        if not _mb_type_is_corroborated(mb_type, album, tracks or [], context):
            mb_type = "album" if mb_type.startswith("album") else mb_type

        # ⭐ MUSICBRAINZ OUTRANKS A TITLE-ONLY HEURISTIC.
        #
        # "ANThology" by Alien Ant Farm matched ``detect_greatest_hits_album``
        # on its NAME ("anthology") and was classified/persisted as
        # ``album+compilation`` even though MusicBrainz says plain Album.
        #
        # ⚠️ SCOPE: a genuinely STORED rich type keeps its precedence (an EP
        # answer must not overwrite a stored ``album+live``); only a
        # ``+compilation`` written by the title heuristic, a title-only guess,
        # or an MBID-bound album yields to a plain MusicBrainz answer.
        try:
            stored_rich = _rich_stored_album_type(effective_stored)
        except Exception:
            stored_rich = None
        title_guess = _title_detected_album_type(artist, album, album_artist)
        title_only = (not stored_rich) and detected == title_guess
        try:
            mbid_bound = bool(_stored_release_group_mbid(tracks or []))
        except Exception:
            mbid_bound = False

        if not (_title_ep_marker and normalize_primary_release_type(mb_type) != "ep"):
            if (
                (mb_type == "album" and detected.casefold().endswith("+compilation"))
                or detected == "album"
                or ("+" not in mb_type and (title_only or mbid_bound))
            ):
                detected = mb_type

    return detected, mb_type, release_group_mbid, original_mb_type


def _needs_release_mbid(artist: str, album: str) -> bool:
    try:
        with db_session() as session:
            row = session.execute(
                text(
                    "SELECT 1 FROM tracks "
                    "WHERE LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = LOWER(:artist) "
                    "AND LOWER(album) = LOWER(:album) "
                    "AND (musicbrainz_album_mbid IS NULL OR TRIM(musicbrainz_album_mbid) = '') "
                    "LIMIT 1"
                ),
                {"artist": artist, "album": album},
            ).first()
        return bool(row)
    except Exception:
        return True


def _cached_release_payload_for_group(
    release_group_mbid: str,
) -> dict[str, Any] | None:
    if not str(release_group_mbid or "").strip():
        return None
    try:
        from db.repositories import release_payload_cache

        payload = release_payload_cache.get_cached_release_payload_by_group(
            str(release_group_mbid).strip()
        )
        if isinstance(payload, dict) and payload.get("tracks"):
            return payload
    except Exception:
        pass
    return None


def _matched_track_scope(
    tracks: list[dict[str, Any]],
    release_payload: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], bool]:
    """The rows a release binding belongs on, and whether a tracklist verified them.

    ⭐ A ROW NOT ON THE RELEASE MUST NOT BE ATTACHED TO IT. The scan used to fan
    the release-group / release MBID onto EVERY row of the album. When the
    release tracklist is available only the rows whose titles appear on it are
    returned (and when nothing matches, NO row is bound). ``verified`` is False
    when no tracklist is known, in which case the whole album is returned and
    the pre-verification behaviour stands.
    """
    if not isinstance(release_payload, dict) or not release_payload.get("tracks"):
        return list(tracks or []), False
    try:
        from services.enrichment.musicbrainz_service import matched_library_tracks

        return matched_library_tracks(tracks or [], release_payload["tracks"]), True
    except Exception:
        return list(tracks or []), False


def _persist_album_type_to_tracks(
    artist: str,
    album: str,
    tracks: list[dict[str, Any]],
    album_type: str,
    release_group_mbid: str | None,
    *,
    replace_secondary: bool = False,
    replace_release_group: bool = False,
    replace_ep_marker: bool = False,
    release_group_disambiguation: str | None = None,
) -> None:
    context = {"artist": artist, "album": album, "album_type": album_type}
    if not album_type:
        return

    primary = normalize_primary_release_type(album_type)
    
    is_rich = "+" in album_type
    pending = [
        str(track.get("id"))
        for track in tracks or []
        if track.get("id") and (
            not str(track.get("musicbrainz_albumtype") or "").strip()
            or (is_rich and str(track.get("musicbrainz_albumtype") or "").strip().lower() == "album")
            # A plain MusicBrainz type must be able to heal a composite written
            # by an older TITLE heuristic (the reported "ANThology") or a
            # wrong EP/Single binding on an album-sized local release.
            or (
                replace_secondary
                and (
                    "+" in str(track.get("musicbrainz_albumtype") or "")
                    or str(track.get("musicbrainz_albumtype") or "").strip().lower()
                    in {"ep", "single"}
                )
            )
            # An explicit EP marker in the album name upgrades a stale plain
            # "album"/"single" type to EP.
            or (
                replace_ep_marker
                and str(track.get("musicbrainz_albumtype") or "").strip().lower()
                in {"album", "single"}
            )
        )
    ]
    if pending:
        try:
            with db_session() as session:
                session.execute(
                    text("""
                        UPDATE tracks
                        SET spotify_album_type = :album_type,
                            releasetype = :primary,
                            musicbrainz_albumtype = :album_type
                        WHERE CAST(id AS TEXT) IN :track_ids
                          AND (
                              COALESCE(NULLIF(TRIM(musicbrainz_albumtype), ''), '') = ''
                              OR (:is_rich = TRUE AND LOWER(TRIM(musicbrainz_albumtype)) = 'album')
                              OR (
                                  :replace_secondary = TRUE
                                  AND (
                                      musicbrainz_albumtype LIKE '%+%'
                                      OR LOWER(TRIM(musicbrainz_albumtype)) IN ('ep', 'single')
                                  )
                              )
                              OR (
                                  :replace_ep_marker = TRUE
                                  AND LOWER(TRIM(musicbrainz_albumtype)) IN ('album', 'single')
                              )
                          )
                    """).bindparams(bindparam("track_ids", expanding=True)),
                    {
                        "album_type": album_type,
                        "primary": primary,
                        "track_ids": pending,
                        "is_rich": is_rich,
                        "replace_secondary": bool(replace_secondary),
                        "replace_ep_marker": bool(replace_ep_marker),
                    },
                )
            for track in tracks or []:
                if str(track.get("id")) in pending:
                    track["spotify_album_type"] = album_type
                    track["releasetype"] = primary
                    track["musicbrainz_albumtype"] = album_type
        except Exception:
            pass

    if release_group_mbid:
        disambiguation_value = str(
            release_group_disambiguation
            if release_group_disambiguation is not None
            else _stored_release_group_disambiguation(tracks)
        ).strip()
        # ⭐ ONLY THE ROWS THAT ARE ON THE RELEASE GET ITS MBID. The release
        # tracklist the guard verified (cached payload for this group) scopes
        # the fan-out; a row that is not on the release stays untouched.
        _scoped_tracks, _verified = _matched_track_scope(
            tracks or [], _cached_release_payload_for_group(release_group_mbid)
        )
        _skip_binding = bool(_verified and not _scoped_tracks)
        if _skip_binding:
            Logger.warning(
                "[ENRICH] No local row matches the release tracklist — "
                "release-group MBID not bound",
                release_group_mbid=release_group_mbid,
                **context,
            )
        _bind_tracks = list(_scoped_tracks) if _verified else list(tracks or [])
        track_ids = [
            str(track.get("id"))
            for track in _bind_tracks
            if track.get("id")
        ]
        if track_ids:
            scope_sql = "CAST(id AS TEXT) IN :track_ids"
            scope_params: dict[str, Any] = {"track_ids": track_ids}
        else:
            scope_sql = ""
            scope_params = {"artist": artist, "album": album}

        def _fan_out_release_group() -> None:
            with db_session() as session:
                if track_ids:
                    statement = text(f"""
                        UPDATE tracks
                        SET musicbrainz_releasegroupid = :release_group_mbid
                        WHERE {scope_sql}
                          AND (
                              :replace_release_group = TRUE
                              OR musicbrainz_releasegroupid IS NULL
                              OR TRIM(musicbrainz_releasegroupid) = ''
                          )
                    """).bindparams(bindparam("track_ids", expanding=True))
                else:
                    statement = text("""
                        UPDATE tracks
                        SET musicbrainz_releasegroupid = :release_group_mbid
                        WHERE LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = LOWER(:artist)
                          AND LOWER(album) = LOWER(:album)
                          AND (
                              :replace_release_group = TRUE
                              OR musicbrainz_releasegroupid IS NULL
                              OR TRIM(musicbrainz_releasegroupid) = ''
                          )
                    """)
                params = {
                    "release_group_mbid": release_group_mbid,
                    "replace_release_group": bool(replace_release_group),
                    **scope_params,
                }
                session.execute(statement, params)

                if disambiguation_value:
                    if track_ids:
                        disamb_statement = text(f"""
                            UPDATE tracks
                            SET release_group_disambiguation = :release_group_disambiguation
                            WHERE {scope_sql}
                              AND (
                                  :replace_release_group = TRUE
                                  OR COALESCE(NULLIF(TRIM(release_group_disambiguation), ''), '') = ''
                              )
                        """).bindparams(bindparam("track_ids", expanding=True))
                    else:
                        disamb_statement = text("""
                            UPDATE tracks
                            SET release_group_disambiguation = :release_group_disambiguation
                            WHERE LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = LOWER(:artist)
                              AND LOWER(album) = LOWER(:album)
                              AND (
                                  :replace_release_group = TRUE
                                  OR COALESCE(NULLIF(TRIM(release_group_disambiguation), ''), '') = ''
                              )
                        """)
                    session.execute(
                        disamb_statement,
                        {
                            "release_group_disambiguation": disambiguation_value,
                            "replace_release_group": bool(replace_release_group),
                            **scope_params,
                        },
                    )

        if not _skip_binding:
            try:
                from db.engine import run_with_deadlock_retry

                # Album-wide UPDATE by predicate — retry a deadlock (see the
                # release-MBID fan-out below).
                run_with_deadlock_retry(_fan_out_release_group)
                for track in _bind_tracks:
                    if replace_release_group or not track.get("musicbrainz_releasegroupid"):
                        track["musicbrainz_releasegroupid"] = release_group_mbid
                        if disambiguation_value:
                            track["release_group_disambiguation"] = disambiguation_value
            except Exception:
                pass

    if _needs_release_mbid(artist, album):
        release_mbid = ""
        _drops_before = 0
        try:
            from api_clients.musicbrainz_http import (
                circuit_drop_count as _mb_drops,
                circuit_remaining_seconds as _mb_remaining,
            )

            _drops_before = int(_mb_drops() or 0)
        except Exception:
            _mb_drops = lambda: 0  # type: ignore[assignment]
            _mb_remaining = lambda: 0.0  # type: ignore[assignment]
        try:
            if str(release_group_mbid or "").strip():
                from services.enrichment.musicbrainz_service import resolve_release_id
                # ⭐ PASS THE LIBRARY'S TRACK COUNT AND TRACKS. Without them this
                # picked the BIGGEST edition in the group (a deluxe/bonus
                # version), which then became the album's release id — and every
                # missing-track comparison measured the library against tracks it
                # was never meant to have. With the tracks, an edition whose
                # TRACKLIST resembles the library wins over a same-counted
                # edition with different songs.
                value = resolve_release_id(
                    release_group_mbid,
                    expected_track_count=len(tracks or []) or None,
                    library_tracks=tracks or [],
                )
                release_mbid = str(value or "").strip()
        except TypeError:
            # Older/newer signature without the keyword — fall back cleanly.
            try:
                from services.enrichment.musicbrainz_service import resolve_release_id
                if str(release_group_mbid or "").strip():
                    release_mbid = str(resolve_release_id(release_group_mbid) or "").strip()
            except Exception:
                pass
        except Exception:
            pass

        provider_outage = False
        try:
            provider_outage = bool(
                int(_mb_drops() or 0) > _drops_before
                or float(_mb_remaining() or 0.0) > 0.0
            )
        except Exception:
            provider_outage = False

        _release_bind_tracks: list[dict[str, Any]] = list(tracks or [])
        _skip_release_binding = False
        if release_mbid and release_mbid != str(release_group_mbid).strip():
            # ⭐ ONLY THE ROWS THAT ARE ON THE CHOSEN RELEASE GET ITS MBID.
            # The payload is the same cached release payload the snapshot uses,
            # so this adds no MusicBrainz request.
            _release_payload = None
            if tracks:
                try:
                    from services.enrichment.musicbrainz_service import (
                        fetch_musicbrainz_release_metadata,
                    )

                    _release_payload = fetch_musicbrainz_release_metadata(release_mbid)
                except Exception:
                    _release_payload = None
            _scoped_release_tracks, _release_verified = _matched_track_scope(
                tracks or [], _release_payload
            )
            if _release_verified and not _scoped_release_tracks:
                Logger.warning(
                    "[ENRICH] No local row matches the chosen release's "
                    "tracklist — release MBID not bound",
                    release_mbid=release_mbid,
                    **context,
                )
                _skip_release_binding = True
            elif _release_verified:
                _release_bind_tracks = list(_scoped_release_tracks)

        if (
            release_mbid
            and release_mbid != str(release_group_mbid).strip()
            and not _skip_release_binding
        ):
            _release_track_ids = [
                str(track.get("id"))
                for track in _release_bind_tracks
                if track.get("id")
            ]

            def _fan_out_release_mbid() -> None:
                if _release_track_ids:
                    statement = text("""
                        UPDATE tracks
                        SET musicbrainz_album_mbid = :release_mbid,
                            musicbrainz_albumid = :release_mbid
                        WHERE CAST(id AS TEXT) IN :track_ids
                          AND (musicbrainz_album_mbid IS NULL OR TRIM(musicbrainz_album_mbid) = '')
                    """).bindparams(bindparam("track_ids", expanding=True))
                    params = {
                        "release_mbid": release_mbid,
                        "track_ids": _release_track_ids,
                    }
                else:
                    statement = text("""
                        UPDATE tracks
                        SET musicbrainz_album_mbid = :release_mbid,
                            musicbrainz_albumid = :release_mbid
                        WHERE LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = LOWER(:artist)
                          AND LOWER(album) = LOWER(:album)
                          AND (musicbrainz_album_mbid IS NULL OR TRIM(musicbrainz_album_mbid) = '')
                    """)
                    params = {
                        "release_mbid": release_mbid,
                        "artist": artist,
                        "album": album,
                    }
                with db_session() as session:
                    session.execute(statement, params)

            try:
                from db.engine import run_with_deadlock_retry

                # ⚠️ RETRY A DEADLOCK. This album-wide UPDATE by predicate
                # deadlocked against the bulk upsert / another fan-out of the
                # SAME album's rows (reported PostgreSQL ``deadlock detected``
                # on ``album='Planets'``). The loser redoes the fan-out.
                run_with_deadlock_retry(_fan_out_release_mbid)
                for track in _release_bind_tracks:
                    if not track.get("musicbrainz_album_mbid"):
                        track["musicbrainz_album_mbid"] = release_mbid
                        track["musicbrainz_albumid"] = release_mbid
            except Exception:
                pass

        if str(release_group_mbid or "").strip() and not provider_outage:
            try:
                from db.engine import run_with_deadlock_retry as _retry_deadlock

                _stamp_track_ids = [
                    str(track.get("id"))
                    for track in tracks or []
                    if track.get("id")
                ]

                def _stamp_release_checked() -> None:
                    if _stamp_track_ids:
                        statement = text(
                            "UPDATE tracks SET release_mbid_checked_at = :now "
                            "WHERE CAST(id AS TEXT) IN :track_ids"
                        ).bindparams(bindparam("track_ids", expanding=True))
                        params = {
                            "now": datetime.now(timezone.utc),
                            "track_ids": _stamp_track_ids,
                        }
                    else:
                        statement = text(
                            "UPDATE tracks SET release_mbid_checked_at = :now "
                            "WHERE LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = LOWER(:artist) "
                            "  AND LOWER(album) = LOWER(:album)"
                        )
                        params = {
                            "now": datetime.now(timezone.utc),
                            "artist": artist,
                            "album": album,
                        }
                    with db_session() as session:
                        session.execute(statement, params)

                _retry_deadlock(_stamp_release_checked)
            except Exception:
                pass
            for track in tracks or []:
                track["release_mbid_checked_at"] = datetime.now(timezone.utc)


def _resolve_album_release_mbid(artist: str, album: str) -> str:
    try:
        with db_session() as session:
            row = session.execute(
                text(
                    "SELECT COALESCE("
                    "NULLIF(TRIM(musicbrainz_album_mbid), ''), "
                    "NULLIF(TRIM(musicbrainz_albumid), '')"
                    ") "
                    "FROM tracks "
                    "WHERE LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = LOWER(:artist) "
                    "  AND LOWER(album) = LOWER(:album) "
                    "  AND ("
                    "    (musicbrainz_album_mbid IS NOT NULL AND TRIM(musicbrainz_album_mbid) <> '') "
                    "    OR (musicbrainz_albumid IS NOT NULL AND TRIM(musicbrainz_albumid) <> '')"
                    "  ) "
                    "LIMIT 1"
                ),
                {"artist": artist, "album": album},
            ).first()
        if not row:
            return ""
        return str(row[0] or "").strip()
    except Exception:
        return ""


def _persist_release_extended_fields(
    artist: str,
    album: str,
    release_mbid: str = "",
    tracks: list[dict[str, Any]] | None = None,
) -> int:
    release_mbid = str(release_mbid or "").strip() or _resolve_album_release_mbid(
        artist, album
    )
    if not release_mbid:
        return 0
    
    try:
        from services.enrichment.musicbrainz_service import (
            fetch_musicbrainz_release_metadata,
        )
        release = fetch_musicbrainz_release_metadata(release_mbid) or {}
    except Exception:
        return 0

    if not release:
        return 0

    _COLUMNS = (
        "recordlabel", "catalognumber", "barcode",
        "releasedate", "media", "releasecountry",
    )

    values: dict[str, str] = {}
    for column in _COLUMNS:
        raw = release.get(column)
        text_value = str(raw or "").strip()
        if text_value:
            values[column] = text_value

    if not values:
        return 0

    set_clause = ", ".join(
        f"{column} = CASE WHEN COALESCE(NULLIF(TRIM({column}), ''), '') = '' "
        f"THEN :{column} ELSE {column} END"
        for column in values
    )
    params: dict[str, Any] = dict(values)
    params.update({"artist": artist, "album": album})
    track_ids = [
        str(track.get("id"))
        for track in tracks or []
        if track.get("id")
    ]
    if track_ids:
        where_sql = "CAST(id AS TEXT) IN :track_ids"
        statement = text(
            f"""
            UPDATE tracks
            SET {set_clause}
            WHERE {where_sql}
            """
        ).bindparams(bindparam("track_ids", expanding=True))
        params["track_ids"] = track_ids
    else:
        statement = text(
            f"""
            UPDATE tracks
            SET {set_clause}
            WHERE LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = LOWER(:artist)
              AND LOWER(album) = LOWER(:album)
            """
        )

    try:
        with db_session() as session:
            result = session.execute(statement, params)
            rows_updated = result.rowcount or 0
            
        for track in tracks or []:
            for column, val in values.items():
                if not str(track.get(column) or "").strip():
                    track[column] = val
                    
        return rows_updated
    except Exception:
        return 0


def _genre_values(label: str, mb_genres_raw: Any, genres_raw: Any) -> tuple[Any, str]:
    mb_list = _json_list(mb_genres_raw)
    mb_list = [str(value).strip() for value in mb_list if str(value).strip()]
    if label.casefold() not in {value.casefold() for value in mb_list}:
        mb_list.insert(0, label)
    
    genres = [value.strip() for value in str(genres_raw or "").split(",") if value.strip()]
    if label.casefold() not in {value.casefold() for value in genres}:
        genres.insert(0, label)
    return mb_list, ", ".join(genres)


def _inject_album_genre(
    track_id: str,
    label: str,
    mb_genres_raw: Any,
    genres_raw: Any,
    *,
    session: Any | None = None,
) -> None:
    from services.enrichment.genre_finalise import finalise_genres

    mb_json, genres_csv = _genre_values(label, mb_genres_raw, genres_raw)
    _final = finalise_genres(
        genres_csv,
        row={
            "genres": genres_csv,
            "is_live": 1 if label == "Live" else 0,
            "is_acoustic": 1 if label == "Acoustic" else 0,
            "is_remix": 1 if label == "Remix" else 0,
        },
        manual=False,
    )
    genres_csv = ", ".join(_final.get("genres") or [])
    _groups = json.dumps(_final.get("genre_source_groups") or {}, ensure_ascii=False)
    params = {
        "mb": json.dumps(mb_json, ensure_ascii=False),
        "genres": genres_csv,
        "groups": _groups,
        "track_id": str(track_id),
    }
    statement = text(
        "UPDATE tracks SET musicbrainz_genres = CAST(:mb AS JSONB), genres = :genres, "
        "genre_source = 'popularr_generated', genre_source_groups = :groups "
        "WHERE id = :track_id"
    )
    if session is not None:
        session.execute(statement, params)
    else:
        with db_session() as owned_session:
            owned_session.execute(statement, params)


def _fetch_artist_lastfm_tags(artist: str) -> None:
    try:
        with db_session() as session:
            row = session.execute(
                text("SELECT lastfm_artist_tags FROM artists WHERE name = :artist"),
                {"artist": artist},
            ).first()
        if row and row[0]:
            return

        from helpers.config_helpers import get_config
        lastfm_config = get_config().get("api_integrations", {}).get("lastfm", {})
        api_key = str(lastfm_config.get("api_key") or "")
        if not lastfm_config.get("enabled") or api_key in {
            "", "your_lastfm_api_key", "YOUR_API_KEY", "<your_api_key>"
        }:
            return

        from api_clients.lastfm import LastFmClient
        tags = LastFmClient(api_key).get_artist_top_tags(artist, limit=15) or []
        names = [str(tag.get("name")) for tag in tags if isinstance(tag, dict) and tag.get("name")]
        if not names:
            return

        with db_session() as session:
            session.execute(
                text("UPDATE artists SET lastfm_artist_tags = :tags WHERE name = :artist"),
                {"tags": json.dumps(names, ensure_ascii=False), "artist": artist},
            )
    except Exception:
        pass


def ensure_album_type(album_row: dict[str, Any], options: dict[str, Any] | None = None) -> str | None:
    options = options or {}
    artist = str(album_row.get("artist") or "").strip()
    album = str(album_row.get("album") or "").strip()
    tracks = album_row.get("tracks") or []

    if not artist or not album:
        return None

    stored_values = [
        str(track.get("musicbrainz_albumtype") or "").strip()
        for track in tracks
        if track.get("id")
    ]
    stored_values = [value for value in stored_values if value]
    stored = set(stored_values)
    stored_rg = _stored_release_group_mbid(tracks)
    _title_ep_marker = _album_title_has_ep_marker(album)
    _ambiguous_stored_rg = _stored_release_group_is_ambiguous(
        artist, album, tracks, stored_rg
    )
    if (
        stored
        and not options.get("force")
        and stored_rg
        and not _title_ep_marker
        and not _ambiguous_stored_rg
    ):
        if len(stored) == 1:
            return next(iter(stored))
        # ⭐ MIXED STORED TAGS ARE NOT A REASON TO RE-SEARCH A BOUND RELEASE.
        #
        # One stale or blank row used to put more than one value in ``stored``,
        # which sent the album through the release-group search on EVERY scan —
        # the exact call that dominates the reported ``release-group/`` 503s.
        # The album already carries a release-group MBID, so the majority stored
        # type is its answer; only a genuine tie re-resolves. Case-only
        # differences count as one value, which also stops a needless search
        # when the rows merely disagree on capitalisation.
        counts = Counter(value.casefold() for value in stored_values)
        best_key, best_count = counts.most_common(1)[0]
        if best_count * 2 > len(stored_values):
            consensus = next(
                value for value in stored_values
                if value.casefold() == best_key
            )
            local_track_count = len(
                [t for t in tracks or [] if str(t.get("title") or "").strip()]
            )
            # Keep the "an 11-track album is not an EP" correction: a stored
            # EP/Single on an album-sized release is the one case the merged
            # checker deliberately re-resolves.
            if not (
                local_track_count > _ALBUM_SIZED_MIN_TRACKS
                and normalize_primary_release_type(consensus) in {"ep", "single"}
            ):
                return consensus

    detected = _detect_album_type(
        artist,
        album,
        str(album_row.get("album_artist") or "") or None,
        str(album_row.get("spotify_album_type") or "") or None,
    )
    try:
        detected, _mb_type, release_group_mbid, _mb_type_raw = _resolve_album_type(
            artist,
            album,
            str(album_row.get("album_artist") or "") or None,
            str(album_row.get("spotify_album_type") or "") or None,
            tracks,
        )
        if not detected:
            return None

        _override = bool(
            _mb_type and "+" not in _mb_type and detected == _mb_type
        ) or bool(_ambiguous_stored_rg)
        _persist_album_type_to_tracks(
            artist,
            album,
            tracks,
            detected,
            release_group_mbid,
            # A plain MusicBrainz answer may replace a composite written by an
            # older title heuristic, or a wrong EP/Single binding on an
            # album-sized release; otherwise only blanks are filled.
            replace_secondary=_override,
            replace_release_group=_override,
            replace_ep_marker=_title_ep_marker,
        )
        return detected
    except Exception:
        return detected


def _apply_live_remix_album_tagging(
    artist: str,
    album: str,
    album_type: str,
    tracks: list[dict[str, Any]],
) -> dict[str, str]:
    lower = (album_type or "").casefold()
    label = live_title_label_for_album_type(album_type)
    is_live_album = bool(label)
    is_remix_album = "+remix" in lower or "(remix)" in lower
    updated_titles: dict[str, str] = {}

    if is_live_album:
        live_type = detect_live_album_type(album, album_type) or (
            "acoustic" if label == "Acoustic" else "live"
        )
        label = "Acoustic" if live_type == "acoustic" else "Live"
        with db_session() as session:
            for track in tracks or []:
                track_id = track.get("id")
                title = str(track.get("title") or "")
                if not track_id or not title:
                    continue
                already_tagged = (
                    (label == "Live" and bool(track.get("is_live")))
                    or (label == "Acoustic" and bool(track.get("is_acoustic")))
                )
                if is_live_or_unplugged_track_title(title):
                    base_title = title
                else:
                    base_title = append_annotation_once(title, label)
                new_title = ensure_live_annotation_at_end(base_title, label)
                title_changed = new_title != title
                if already_tagged and not title_changed:
                    continue
                try:
                    with _row_savepoint(session):
                        result = session.execute(
                            text("""
                                UPDATE tracks
                                SET is_live = :is_live,
                                    is_acoustic = :is_acoustic,
                                    album_context_live = 1,
                                    title = :title
                                WHERE id = :track_id
                            """),
                            {
                                "is_live": 1 if label == "Live" else 0,
                                "is_acoustic": 1 if label == "Acoustic" else 0,
                                "title": new_title,
                                "track_id": str(track_id),
                            },
                        )
                        _inject_album_genre(
                            str(track_id),
                            label,
                            track.get("musicbrainz_genres"),
                            track.get("genres"),
                            session=session,
                        )
                    if result.rowcount and result.rowcount > 0:
                        track["is_live"] = 1 if label == "Live" else 0
                        track["is_acoustic"] = 1 if label == "Acoustic" else 0
                        track["album_context_live"] = 1
                        track["title"] = new_title
                        if title_changed:
                            updated_titles[str(track_id)] = new_title
                        mb_json, genres_csv = _genre_values(label, track.get("musicbrainz_genres"), track.get("genres"))
                        track["musicbrainz_genres"] = mb_json
                        track["genres"] = genres_csv
                except Exception:
                    pass

    if is_remix_album:
        with db_session() as session:
            for track in tracks or []:
                track_id = track.get("id")
                if not track_id:
                    continue
                try:
                    with _row_savepoint(session):
                        result = session.execute(
                            text("UPDATE tracks SET is_remix = 1 WHERE id = :track_id AND COALESCE(is_remix, 0) = 0"),
                            {"track_id": str(track_id)},
                        )
                        _inject_album_genre(
                            str(track_id),
                            "Remix",
                            track.get("musicbrainz_genres"),
                            track.get("genres"),
                            session=session,
                        )
                    if result.rowcount and result.rowcount > 0:
                        track["is_remix"] = 1
                        mb_json, genres_csv = _genre_values("Remix", track.get("musicbrainz_genres"), track.get("genres"))
                        track["musicbrainz_genres"] = mb_json
                        track["genres"] = genres_csv
                except Exception:
                    pass

    return updated_titles


def repair_live_album_track_titles(
    artist: str,
    album: str,
    *,
    fallback_album_type: str | None = None,
) -> dict[str, str]:
    """Re-apply the live/acoustic title suffix AFTER metadata lookup.

    The album stage runs before per-track metadata lookup. That lookup
    overwrites a live album's titles with MusicBrainz release titles, many of
    which carry no "(Live)" suffix, so the titles must be repaired again once
    the lookup and metadata review have finished.

    Returns ``{track_id: new_title}`` for every row whose title changed.
    """
    rows: list[dict[str, Any]] = []
    try:
        with db_session() as session:
            result = session.execute(
                text("""
                    SELECT CAST(id AS TEXT) AS id,
                           title,
                           musicbrainz_albumtype,
                           spotify_album_type,
                           releasetype,
                           musicbrainz_genres,
                           genres
                    FROM tracks
                    WHERE LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = LOWER(:artist)
                      AND LOWER(COALESCE(album, '')) = LOWER(:album)
                    ORDER BY COALESCE(disc_number, '1'), track_number, title
                """),
                {"artist": artist, "album": album},
            )
            rows = [dict(r._mapping) for r in result.fetchall()]
    except Exception:
        return {}
    if not rows:
        return {}

    album_type = ""
    row_types = [
        str(
            row.get("musicbrainz_albumtype")
            or row.get("spotify_album_type")
            or row.get("releasetype")
            or ""
        ).strip()
        for row in rows
    ]
    row_types = [value for value in row_types if value]
    if row_types:
        for value in row_types:
            if live_title_label_for_album_type(value):
                album_type = value
                break
        if not album_type:
            return {}
    elif fallback_album_type:
        album_type = str(fallback_album_type).strip()
    if not live_title_label_for_album_type(album_type):
        return {}
    try:
        return _apply_live_remix_album_tagging(
            artist, album, album_type, rows
        ) or {}
    except Exception:
        return {}


def _persist_alternate_takes(album_context: dict[str, Any]) -> None:
    alternate_takes = (album_context or {}).get("alternate_takes") or {}
    with db_session() as session:
        for _, variants in alternate_takes.items():
            if not isinstance(variants, list) or len(variants) < 2:
                continue
            base_track = next(
                (
                    v for v in variants
                    if isinstance(v, dict)
                    and not is_alternate_or_bonus_title(str(v.get("title") or ""))
                ),
                variants[0],
            )
            base_id = base_track.get("id") if isinstance(base_track, dict) else None
            if not base_id:
                continue
            for variant in variants:
                if variant is base_track:
                    continue
                alternate_id = variant.get("id") if isinstance(variant, dict) else None
                if not alternate_id or str(alternate_id) == str(base_id):
                    continue
                try:
                    with _row_savepoint(session):
                        result = session.execute(
                            text(
                                "UPDATE tracks SET alternate_take = 1, base_track_id = :base_id "
                                "WHERE id = :alternate_id AND COALESCE(alternate_take, 0) = 0"
                            ),
                            {"base_id": str(base_id), "alternate_id": str(alternate_id)},
                        )
                    if result.rowcount and result.rowcount > 0:
                        variant["alternate_take"] = 1
                        variant["base_track_id"] = str(base_id)
                except Exception:
                    pass


def _get_discogs_token() -> str | None:
    try:
        from helpers.config_helpers import get_config
        token = get_config().get("api_integrations", {}).get("discogs", {}).get("token")
        token_text = str(token or "").strip()
        if token_text.casefold() in {"", "your_discogs_token", "your_token", "placeholder"}:
            return None
        return token_text
    except Exception:
        return None


def _resolve_soundtrack_placeholders(
    artist: str,
    album: str,
    release_group_mbid: str | None,
    album_tracks: list[dict[str, Any]],
) -> tuple[str, str | None]:
    resolved = ""
    resolved_rg = release_group_mbid

    def _usable_credit(value: str) -> str:
        text = str(value or "").strip()
        return "" if text.casefold() in {"", "soundtrack", "soundtracks"} else text

    if release_group_mbid:
        try:
            service = get_shared_mb_service()
            rg_data = service.get_release_group_by_id(
                release_group_mbid,
                includes=["artist-credits"],
            )
            if isinstance(rg_data, dict) and rg_data.get("artist-credit"):
                resolved = _usable_credit("".join(
                    str(credit.get("name") or "") + str(credit.get("joinphrase") or "")
                    for credit in rg_data["artist-credit"]
                    if isinstance(credit, dict)
                ))
        except Exception:
            pass

    if not resolved:
        clean_album = _sanitize_release_name(album)
        try:
            service = get_shared_mb_service()
            matches = service.search_releasegroup_matches(
                artist,
                clean_album,
                limit=5,
            ) or []
        except Exception:
            matches = []

        best = next((m for m in matches if isinstance(m, dict)), None)
        candidate_mbid = str((best or {}).get("id") or "").strip()
        credits = (best or {}).get("artist_credit") or (best or {}).get("artist-credit") or []
        candidate_artist = _usable_credit("".join(
            str(credit.get("name") or "") + str(credit.get("joinphrase") or "")
            for credit in credits
            if isinstance(credit, dict)
        )) or _usable_credit(str((best or {}).get("artist") or ""))

        score = float((best or {}).get("match_score") or 0)
        if candidate_artist and score >= 0.8:
            resolved = candidate_artist
            if candidate_mbid:
                resolved_rg = resolved_rg or candidate_mbid
        elif candidate_mbid and not resolved_rg:
            resolved_rg = candidate_mbid

    return resolved, resolved_rg


def _correct_soundtrack_album_artist(
    artist: str,
    album: str,
    album_artist: str | None,
    release_group_mbid: str | None,
    album_tracks: list[dict[str, Any]],
    album_context: dict[str, Any],
) -> None:
    if album_artist is None and album_tracks:
        album_artist = next((str(t.get("album_artist") or "") for t in album_tracks if t.get("album_artist")), "")
        
    current_album_artist = (album_artist or "").strip()
    if current_album_artist.casefold() not in {"soundtrack", "soundtracks"}:
        return

    if not release_group_mbid and album_tracks:
        release_group_mbid = next((str(t.get("musicbrainz_releasegroupid") or "") for t in album_tracks if t.get("musicbrainz_releasegroupid")), "")

    mb_credit_name, resolved_rg = _resolve_soundtrack_placeholders(
        artist, album, release_group_mbid, album_tracks
    )
    if resolved_rg and resolved_rg != release_group_mbid:
        release_group_mbid = resolved_rg

    if not mb_credit_name:
        return

    try:
        with db_session() as session:
            session.execute(
                text("""
                    UPDATE tracks
                    SET album_artist = :new_album_artist
                    WHERE LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = LOWER(:artist)
                      AND LOWER(album) = LOWER(:album)
                      AND LOWER(TRIM(album_artist)) IN ('soundtrack', 'soundtracks')
                """),
                {
                    "new_album_artist": mb_credit_name,
                    "artist": artist,
                    "album": album
                },
            )
            
        if album_context is not None:
            album_context["album_artist"] = mb_credit_name
                
        from services.metadata.tag_file_service import update_file_tags
        from services.metadata.file_write_policy import filter_library_file_tags
        from helpers.config_helpers import get_config
        import os

        _album_artist_tags = filter_library_file_tags({"album_artist": mb_credit_name})
        if not _album_artist_tags:
            return
        
        music_root = ((get_config().get("music", {}) or {}).get("root") or os.environ.get("MUSIC_ROOT", "/music"))
        
        for track in album_tracks:
            track["album_artist"] = mb_credit_name
            file_path = track.get("file_path")
            if not file_path:
                continue
                
            resolved = str(file_path)
            if not os.path.isabs(resolved):
                resolved = os.path.join(music_root, resolved)
                
            if os.path.exists(resolved):
                try:
                    update_file_tags(resolved, _album_artist_tags)
                except Exception:
                    pass
    except Exception:
        pass


def _run_full_enrichment(
    artist: str,
    album: str,
    album_context: dict[str, Any],
    album_tracks: list[dict[str, Any]],
    detected_type: str,
    options: dict[str, Any],
    discogs_token: str | None,
    album_artist: str | None = None,
    release_group_mbid: str | None = None,
) -> tuple[dict[str, Any], dict[str, list[Any]]]:
    """Full per-album enrichment. Runs at most ONCE per album per scan.

    ⚠️ IT WAS RUNNING TWICE ON A METADATA SCAN.

    ``enrich_album`` calls this when ``not defer_full``, and
    ``enrich_album_extras`` calls it unconditionally. ``defer_full_enrichment``
    is only set for a ``_full_pass``, so on a metadata-only scan both fire and
    every sub-step is paid twice: the album-art hunt (Navidrome → CAA → AudioDB
    → Discogs, which is ONLINE and uncached for an album that has no art), the
    release-extended MusicBrainz fetch, the per-row releasecountry UPDATE, and —
    on a remix album — a genre write for every track.

    The memo is keyed on ``album_context``, which is built once per album and
    handed to BOTH call sites, so the second call returns the first call's
    result instead of recomputing it. Returning the cached TUPLE matters:
    ``enrich_album_extras`` assigns these values onto ``album_result``, so a
    "return early with nothing" guard would blank ``similar_artists`` and
    ``artist_metadata`` for the rest of the album's processing.
    """
    _memo = album_context.get("_full_enrichment_result") if isinstance(album_context, dict) else None
    if isinstance(_memo, tuple) and len(_memo) == 2:
        return _memo

    art_source = _fetch_album_art_with_fallback(artist, album, discogs_token)
    metadata = _read_artist_metadata(artist)
    _fetch_artist_lastfm_tags(artist)
    _persist_release_extended_fields(artist, album, tracks=album_tracks)
    _correct_soundtrack_album_artist(artist, album, album_artist, release_group_mbid, album_tracks, album_context)

    if metadata.get("country"):
        try:
            with db_session() as session:
                session.execute(
                    text(
                        "UPDATE tracks SET releasecountry = :country "
                        "WHERE COALESCE(NULLIF(album_artist, ''), artist) = :artist "
                        "AND (releasecountry IS NULL OR TRIM(releasecountry) = '')"
                    ),
                    {"country": metadata["country"], "artist": artist},
                )
            for track in album_tracks:
                if not track.get("releasecountry"):
                    track["releasecountry"] = metadata["country"]
        except Exception:
            pass

    _fetch_musicbrainz_artist_id(artist, album_tracks)
    _similar_cached = _read_similar_artists(artist)
    similar = {
        "lastfm": _similar_cached["lastfm"] or [],
        "listenbrainz": _similar_cached["listenbrainz"] or [],
    }
    _fetch_discogs_artist_id(artist, options)
    _apply_live_remix_album_tagging(artist, album, detected_type, album_tracks)
    _persist_alternate_takes(album_context)

    if isinstance(album_context, dict):
        # Remember the result so the other call site (whichever runs second)
        # reuses it — see the docstring for why this must be the values, not a
        # bare "already done" flag.
        album_context["_full_enrichment_result"] = (metadata, similar)
    return metadata, similar


_DISCOGS_LOOKUP_STATUS = __import__("threading").local()


def _resolve_discogs_album_id(artist: str, album: str) -> str | None:
    _DISCOGS_LOOKUP_STATUS.confirmed = False
    try:
        from services.metadata.album_lookup_skip_service import album_lookup_skip
        if album_lookup_skip(artist, album):
            return None
    except Exception:
        pass

    from helpers.normalization_service import normalize_title_for_lookup
    from services.enrichment.discogs_service import (
        _sanitize_release_name,
        lookup_discogs_album,
    )
    from services.popularity.release_cache_service import get_cached_artist_release_rows

    wanted = normalize_title_for_lookup(_sanitize_release_name(album))
    if not wanted:
        return None

    try:
        rows = get_cached_artist_release_rows(artist, "discogs") or []
    except Exception:
        rows = []
    for row in rows:
        cached_title = normalize_title_for_lookup(
            _sanitize_release_name(str(row.get("title") or ""))
        )
        if cached_title and cached_title == wanted:
            release_id = str(row.get("release_id") or "").strip()
            if release_id:
                _DISCOGS_LOOKUP_STATUS.confirmed = True
                return release_id

    try:
        payload = lookup_discogs_album(artist, album)
    except Exception:
        return None
    if not payload.get("success"):
        return None
    _DISCOGS_LOOKUP_STATUS.confirmed = True
    for hit in payload.get("results") or []:
        hit_title = normalize_title_for_lookup(
            _sanitize_release_name(str(hit.get("title") or ""))
        )
        if hit_title and hit_title == wanted:
            release_id = str(hit.get("id") or "").strip()
            if release_id:
                return release_id
    return None


def _record_discogs_album_id(artist: str, album: str, token: str | None) -> None:
    if not token:
        return
    try:
        from datetime import datetime, timezone

        from db.repositories.metadata import (
            album_missing_discogs_id,
            fill_album_discogs_id,
            stamp_discogs_album_id_checked,
        )

        if not album_missing_discogs_id(artist=artist, album=album):
            return
        _DISCOGS_LOOKUP_STATUS.confirmed = None
        resolved = _resolve_discogs_album_id(artist, album)
        _confirmed = getattr(_DISCOGS_LOOKUP_STATUS, "confirmed", None)
        if resolved:
            fill_album_discogs_id(
                artist=artist, album=album, discogs_id=resolved
            )
            if _confirmed is True:
                stamp_discogs_album_id_checked(
                    artist=artist, album=album,
                    checked_at=datetime.now(timezone.utc),
                )
            return
        if _confirmed is True:
            stamp_discogs_album_id_checked(
                artist=artist, album=album,
                checked_at=datetime.now(timezone.utc),
            )
    except Exception:
        pass


def enrich_album_extras(
    *,
    artist: str,
    album: str,
    album_context: dict[str, Any],
    album_tracks: list[dict[str, Any]],
    detected_type: str,
    options: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, list[Any]], dict[str, Any]]:
    context = {"artist": artist, "album": album}
    if not _mb_type_is_corroborated(detected_type, album, album_tracks, context):
        detected_type = "album"

    discogs_token = _get_discogs_token()
    metadata, similar = _run_full_enrichment(
        artist,
        album,
        album_context,
        album_tracks,
        detected_type,
        options,
        discogs_token,
        album_artist=None,
        release_group_mbid=None
    )
    
    extra_context: dict[str, Any] = {}
    if metadata.get("country"):
        extra_context["artist_country"] = metadata["country"]
    if similar.get("lastfm"):
        extra_context["similar_artists_lastfm"] = similar["lastfm"]
    if similar.get("listenbrainz"):
        extra_context["similar_artists_listenbrainz"] = similar["listenbrainz"]

    external_genres = _fetch_external_genres(artist)
    if external_genres.get("audiodb_genres"):
        extra_context["audiodb_genres"] = external_genres["audiodb_genres"]
    if external_genres.get("wikidata_genres"):
        extra_context["wikidata_genres"] = external_genres["wikidata_genres"]

    _record_discogs_album_id(artist, album, discogs_token)

    return extra_context, similar, metadata


def track_carries_live_state(track: dict[str, Any]) -> bool:
    """True when a track row MIGHT need a live/acoustic revert."""
    if not isinstance(track, dict):
        return True

    if row_get(track, "is_live") or row_get(track, "is_acoustic") or row_get(track, "album_context_live"):
        return True

    title = str(track.get("title") or "")
    if title and strip_live_acoustic_suffix(title) != title:
        return True

    if _drop_live_genres_from_json(track.get("musicbrainz_genres")) is not None:
        return True
    if _drop_live_genres_from_csv(track.get("genres")) is not None:
        return True

    return False


def revert_track_live_state(track_id: str) -> bool:
    """Undo live/acoustic tagging for one track. Returns True when it changed something."""
    context = {"track_id": str(track_id)}
    try:
        with db_session() as session:
            row = session.execute(
                text(
                    "SELECT title, file_path, genres, musicbrainz_genres, "
                    "COALESCE(is_live, 0) AS is_live, "
                    "COALESCE(is_acoustic, 0) AS is_acoustic, "
                    "COALESCE(album_context_live, 0) AS album_context_live "
                    "FROM tracks WHERE CAST(id AS TEXT) = :track_id"
                ),
                {"track_id": str(track_id)},
            ).mappings().first()
            if not row:
                return False

            old_title = str(row_get(row, "title") or "")
            new_title = strip_live_acoustic_suffix(old_title)
            new_mb = _drop_live_genres_from_json(row_get(row, "musicbrainz_genres"))
            new_genres = _drop_live_genres_from_csv(row_get(row, "genres"))
            flags_set = bool(
                row_get(row, "is_live")
                or row_get(row, "is_acoustic")
                or row_get(row, "album_context_live")
            )

            if (
                new_title == old_title
                and new_mb is None
                and new_genres is None
                and not flags_set
            ):
                return False

            session.execute(
                text("""
                    UPDATE tracks
                    SET title = :title,
                        is_live = 0,
                        is_acoustic = 0,
                        album_context_live = 0,
                        musicbrainz_genres = COALESCE(CAST(:mb AS JSONB), musicbrainz_genres),
                        genres = COALESCE(:genres, genres)
                    WHERE CAST(id AS TEXT) = :track_id
                """),
                {
                    "track_id": str(track_id),
                    "title": new_title or old_title,
                    "mb": new_mb,
                    "genres": new_genres,
                },
            )
            file_path = row_get(row, "file_path")

        if new_title != old_title and file_path:
            try:
                from services.metadata.tag_file_service import update_file_tags
                resolved = str(file_path)
                if not os.path.isabs(resolved):
                    from helpers.config_helpers import get_config
                    music_root = (
                        (get_config().get("music", {}) or {}).get("root")
                        or os.environ.get("MUSIC_ROOT", "/music")
                    )
                    resolved = os.path.join(music_root, resolved)
                if os.path.exists(resolved):
                    tags: dict[str, Any] = {"title": new_title or old_title}
                    if new_genres is not None:
                        tags["genres"] = [value.strip() for value in new_genres.split(",") if value.strip()]
                    from services.metadata.file_write_policy import filter_library_file_tags

                    tags = filter_library_file_tags(tags)
                    if tags:
                        update_file_tags(resolved, tags)
            except Exception:
                pass

        return True
    except Exception:
        return False


def _drop_live_genres_from_json(raw: Any) -> str | None:
    if not raw:
        return None
    parsed = _json_list(raw)
    kept = [value for value in parsed if str(value).strip().casefold() not in {"live", "acoustic"}]
    return json.dumps(kept, ensure_ascii=False) if kept != parsed else None


def _drop_live_genres_from_csv(raw: Any) -> str | None:
    if not raw:
        return None
    parts = [value.strip() for value in str(raw).split(",") if value.strip()]
    kept = [value for value in parts if value.casefold() not in {"live", "acoustic"}]
    return ", ".join(kept) if kept != parts else None


def enrich_album(
    *,
    album_row: dict[str, Any],
    album_context: dict[str, Any],
    stat_eligible_tracks: list[dict[str, Any]],
    options: dict[str, Any],
) -> dict[str, Any]:
    artist = str(album_row.get("artist") or "").strip()
    album = str(album_row.get("album") or "").strip()
    album_artist = str(album_row.get("album_artist") or "").strip()
    spotify_type = str(
        album_row.get("musicbrainz_album_type")
        or album_row.get("spotify_album_type")
        or ""
    ).strip()
    album_tracks = album_row.get("tracks") or []

    singles_pass = bool(
        options.get("singles_only")
        or options.get("singles_with_missing_popularity")
        or options.get("singles_detection_only")
    )
    popularity_pass = bool(options.get("popularity_only"))
    finalise_pass = bool(options.get("finalise_only"))
    defer_full = bool(options.get("defer_full_enrichment"))
    metadata: dict[str, Any] = {"country": None, "bio": None, "image_url": None}
    similar: dict[str, list[Any]] = {"lastfm": [], "listenbrainz": []}
    detected_type = "album"
    is_heterogeneous = False
    mb_type_raw: str | None = None
    release_group_mbid: str | None = None

    def _result(detected: str, heterogeneous: bool) -> dict[str, Any]:
        extras: dict[str, Any] = {}
        if metadata.get("country"):
            extras["artist_country"] = metadata["country"]
        if similar.get("lastfm"):
            extras["similar_artists_lastfm"] = similar["lastfm"]
        if similar.get("listenbrainz"):
            extras["similar_artists_listenbrainz"] = similar["listenbrainz"]
        if mb_type_raw:
            extras["musicbrainz_secondary_type_raw"] = mb_type_raw
        return {
            "album_row": album_row,
            "album_context": {**album_context, **extras},
            "stat_eligible_tracks": stat_eligible_tracks,
            "detected_album_type": detected,
            "musicbrainz_secondary_type_raw": mb_type_raw,
            "is_heterogeneous": heterogeneous,
            "similar_artists": similar,
            "artist_metadata": metadata,
        }

    # ⚠️ ONE CHECK, NOT SIX FAILED SECTIONS. While the DB breaker is open each
    # section below (album art, artist metadata, MB/Discogs IDs, similar artists)
    # failed on its own and logged an ERROR — six lines per album that wrote
    # nothing. Skip the album's enrichment as a unit; the scan aborts at the
    # next album boundary.
    try:
        from db.engine import is_db_outage_active
        from helpers.logging_config import log_unified

        if is_db_outage_active():
            Logger.warning(
                "[ENRICH] database unavailable — skipping enrichment",
                artist=artist, album=album,
            )
            log_unified(
                f"[ENRICH] Database unavailable — skipping enrichment for "
                f"'{artist} - {album}'"
            )
            return {
                "album_row": album_row,
                "album_context": album_context,
                "stat_eligible_tracks": stat_eligible_tracks,
                "detected_album_type": (
                    str(
                        album_row.get("musicbrainz_album_type")
                        or album_row.get("spotify_album_type")
                        or "album"
                    ).strip()
                    or "album"
                ),
                "musicbrainz_secondary_type_raw": None,
                "is_heterogeneous": False,
                "similar_artists": {"lastfm": [], "listenbrainz": []},
                "artist_metadata": {"country": None, "bio": None, "image_url": None},
                "skipped_db_outage": True,
            }
    except ImportError:
        pass

    with _album_scan_guard(artist, album) as acquired:
        if not acquired:
            # A concurrent enrichment (typically the abandoned worker from the
            # previous attempt, still holding the guard) owns this album. Mark
            # the result so the scan runner does not read this fast, empty
            # return as a completed enrichment and move on with no metadata.
            in_progress = _result(detected_type, is_heterogeneous)
            in_progress["album_scan_in_progress"] = True
            return in_progress

        try:
            metadata_completion = bool(options.get("metadata_completion"))
            if (popularity_pass or finalise_pass) and not metadata_completion:
                effective_stored = spotify_type or _stored_album_type(album_tracks)
                detected_type = _detect_album_type(artist, album, album_artist or None, effective_stored or None)
                is_heterogeneous = any(marker in detected_type.casefold() for marker in _HETEROGENEOUS_MARKERS)
            else:
                detected_type, mb_type, release_group_mbid, mb_type_raw = _resolve_album_type(
                    artist, album, album_artist or None, spotify_type or None, album_tracks
                )
                is_heterogeneous = any(marker in detected_type.casefold() for marker in _HETEROGENEOUS_MARKERS)
                _override = bool(
                    mb_type and "+" not in mb_type and detected_type == mb_type
                )
                _persist_album_type_to_tracks(
                    artist,
                    album,
                    album_tracks,
                    detected_type,
                    release_group_mbid,
                    replace_secondary=_override,
                    replace_release_group=_override,
                    replace_ep_marker=_album_title_has_ep_marker(album),
                )

                if "+compilation" in detected_type.casefold() or "+soundtrack" in detected_type.casefold():
                    with db_session() as session:
                        session.execute(
                            text(
                                "UPDATE tracks SET is_compilation = 1 "
                                "WHERE COALESCE(NULLIF(album_artist, ''), artist) = :artist "
                                "AND album = :album AND COALESCE(is_compilation, 0) = 0"
                            ),
                            {"artist": artist, "album": album},
                        )
                    for track in album_tracks:
                        if not track.get("is_compilation"):
                            track["is_compilation"] = 1

            discogs_token = _get_discogs_token()
            if metadata_completion or (not popularity_pass and not singles_pass and not defer_full):
                metadata, similar = _run_full_enrichment(
                    artist, album, album_context, album_tracks, detected_type, options, discogs_token,
                    album_artist=album_artist or None, release_group_mbid=release_group_mbid
                )
        except Exception:
            pass

        return _result(detected_type, is_heterogeneous)

"""Navidrome artist import service.

Core service for importing artist/album/track data from Navidrome into
the Popularr database. Coordinates between Navidrome API calls, metadata
processing, and database persistence.

Key Functions:
    - scan_artist_to_db(): Full artist import pipeline (API fetch, metadata
      extraction, DB upsert).
    - fetch_artist_albums(): Get all albums for an artist from Navidrome.
    - fetch_album_tracks(): Get all tracks for an album from Navidrome.

Architecture:
    Uses ``db.repositories.tracks.upsert_track_payload`` for PostgreSQL-safe
    writes. Compatible with both old-style direct calls and new repository
    path. Cleanup hooks run after import to maintain data integrity.
"""

from __future__ import annotations

import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from typing import Any

import structlog

logger = structlog.get_logger(__name__)

from api_clients.navidrome import NavidromeClient
from db.repositories.tracks import upsert_track_payload, upsert_tracks_bulk
from services.catalogue_mutation_lock import catalogue_mutation_lock
from sqlalchemy import bindparam, text
from db.engine import DatabaseUnavailable, db_session
from helpers.logging_config import log_navidrome_import
from helpers.normalization_service import (
    strip_album_edition_marker,
    strip_appended_album_version,
)
from helpers.text_utils import _clean_artist_name_for_storage
from services.scanning.cleanup import (
    cleanup_empty_artist_dirs,
    cleanup_stale_album_tracks_if_needed,
    cleanup_stale_artist_tracks_if_needed,
    normalize_existing_artist_rows_safe,
    sanitize_artist_rows_safe,
)
from services.scanning.filters import should_skip_album, should_skip_cached_album
from services.scanning.navidrome_album_state import (
    can_fast_skip_album,
    load_album_states,
    save_album_state,
)
from services.scanning.metadata_extractor import extract_album_metadata, extract_track_metadata
from services.scanning.reconciliation import (
    LOCAL_AUTHORITY_FIELDS,
    adopt_navidrome_track_id,
    album_fingerprint_diff,
    build_existing_indexes,
    db_album_fingerprint,
    find_adoptable_track_id,
    invalidate_track_id_caches,
    local_authority_conflicts,
    local_authority_values_match,
    malformed_local_authority_fields,
    mark_navidrome_import_confirmed,
    mark_navidrome_import_seen,
    navidrome_album_fingerprint,
    path_keys,
)
from services.scanning.scan_state import is_stop_requested
from services.scanning.payload_builder import build_track_payload
from services.metadata.disc_number import disc_number_int

# Compatibility name for tests/older callers: the emit target is the split
# Navidrome import log, not the unified scan log.
log_unified = log_navidrome_import


@contextmanager
def _import_write_guard(operation: str, *, artist: str = "", album: str = ""):
    """Hold the catalogue mutation lock only for the import's short DB write.

    ⚠️ The import used to hold ``navidrome_import`` for the ENTIRE multi-hour
    run, so the concurrent popularity scan's file-tag writes, V2 rating apply
    and playlist publishing each timed out after 30 seconds and failed. The
    lock is needed to serialise the actual catalogue mutation, not the HTTP
    fetches and metadata prep that dominate an import, so each write takes it
    briefly and releases it immediately.
    """
    with catalogue_mutation_lock(
        "navidrome_import", timeout=90.0, operation=operation
    ) as acquired:
        if not acquired:
            logger.warning(
                "Navidrome import write skipped — catalogue mutation lock unavailable",
                operation=operation,
                artist=artist or None,
                album=album or None,
            )
        yield acquired

def _navidrome_song_is_live(client: Any, song_id: str) -> bool:
    """True when Navidrome still serves this song ID.

    A per-album ``live_ids`` set cannot see an old ID that is still live under
    another album/artist spelling, which let two parallel artist workers adopt
    the same pair in opposite directions (``7lIS ↔ 2amJ``). Probe the old ID
    before adopting: if Navidrome still has it, the new ID is a duplicate view,
    not a renamed/re-encoded successor.
    """
    if client is None or not str(song_id or "").strip():
        return False
    get_song = getattr(client, "get_song", None)
    if not callable(get_song):
        return False
    try:
        data = get_song(str(song_id)) or {}
        return bool(
            isinstance(data, dict)
            and (data.get("id") or data.get("songId"))
        )
    except Exception:
        return False


VA_ALBUM_ARTIST_VARIANTS = frozenset({
    "various artists", "various", "v/a", "va", "compilation", "original soundtrack",
    # A bare ``soundtrack`` is album-artist-like on dozens of OST rips, and
    # ``_has_various_artist_part`` (which READS the stored value) already treats
    # it as one. Leaving it out here meant the read and the write disagreed: a
    # row could be recognised as Various Artists and then not written as one.
    "soundtrack", "ost",
})

# ── Album-level dedupe for one full import run ──────────────────────────────
# A Navidrome VA album can appear once per multi-artist view
# ("Various Artists • HIM", "Various Artists • Martyr AD", …). Importing each
# view repeats the same album/tracks and races the album_artist value. The
# pipeline passes dedupe_albums=True; the set is reset at run start.
_ALBUM_DEDUPE_LOCK = threading.Lock()
_PROCESSED_ALBUM_IDS: set[str] = set()
_PROCESSED_ALBUM_CONTENT: set[tuple[str, frozenset[str]]] = set()


def reset_album_dedupe() -> None:
    with _ALBUM_DEDUPE_LOCK:
        _PROCESSED_ALBUM_IDS.clear()
        _PROCESSED_ALBUM_CONTENT.clear()


def _claim_album_id(album_id: str) -> bool:
    if not album_id:
        return True
    with _ALBUM_DEDUPE_LOCK:
        if album_id in _PROCESSED_ALBUM_IDS:
            return False
        _PROCESSED_ALBUM_IDS.add(album_id)
        return True


def _claim_album_content(album_name: str, track_ids: set[str]) -> bool:
    if not track_ids:
        return True
    key = (
        strip_album_edition_marker(str(album_name or "")).casefold().strip(),
        frozenset(track_ids),
    )
    with _ALBUM_DEDUPE_LOCK:
        if key in _PROCESSED_ALBUM_CONTENT:
            return False
        _PROCESSED_ALBUM_CONTENT.add(key)
        return True


def _fast_skip_unchanged_albums_enabled() -> bool:
    try:
        from helpers.config_helpers import get_config

        return bool(
            (get_config().get("navidrome") or {}).get(
                "fast_skip_unchanged_albums", True
            )
        )
    except Exception:
        return True


def _album_fetch_workers() -> int:
    """Bounded parallel album-tracklist fetch workers for one artist."""
    try:
        from helpers.config_helpers import get_config

        value = int(
            (get_config().get("navidrome") or {}).get(
                "album_fetch_workers", 6
            )
        )
    except Exception:
        value = 6
    return max(1, min(8, value))


def _heal_contaminated_va_album_artist(
    track_payloads: list[dict[str, Any]], album_artist: str,
    *, session: Any | None = None,
) -> int:
    """Correct a stored "Various Artists" on an album that is NOT a compilation.

    ⚠️⚠️ WHY THIS EXISTS. ``album_artist`` is a local-authority field, so the
    import DELIBERATELY preserves a stored value against an incoming one — that
    guard is what stops a Navidrome scan reverting a real local correction. The
    side effect is that rows polluted by the old artist-keyed slot (see
    ``_album_artist_state_key``) would keep "Various Artists" forever, because
    the guard reads that as a correction the user made.

    Reported: *"A heap of albums are being imported as various artists even
    though they are in Navidrome under their regular artist name"* — so the fix
    has to repair what is already stored, not only prevent new pollution.

    THE DISCRIMINATOR IS SOUND: a genuine compilation has several different
    TRACK artists. Here every track of the album carries the SAME artist, and
    that artist is the resolved specific album artist. A real "Various Artists"
    album can never satisfy that, so this cannot rewrite one.
    """
    resolved = _clean_artist_name_for_storage(album_artist or "")
    if not resolved or _has_various_artist_part(resolved):
        return 0

    ids: list[str] = []
    for payload in track_payloads:
        track_artist = _clean_artist_name_for_storage(
            str(payload.get("artist") or "")
        )
        # One differing track artist means this album has several performers —
        # a compilation — so leave it alone.
        if not track_artist or track_artist.casefold() != resolved.casefold():
            return 0
        if payload.get("id"):
            ids.append(str(payload.get("id")))
    if len(ids) < 2:
        # A single-track "album" proves nothing about whether it is a
        # compilation; too little evidence to overwrite a stored value.
        return 0

    try:
        _stmt = text(
            "UPDATE tracks SET album_artist = :value "
            "WHERE CAST(id AS TEXT) IN :ids "
            "AND (LOWER(COALESCE(album_artist, '')) LIKE '%various%' "
            "     OR LOWER(COALESCE(album_artist, '')) IN ('va', 'v/a', 'compilation'))"
        ).bindparams(bindparam("ids", expanding=True))
        if session is not None:
            result = session.execute(_stmt, {"value": resolved, "ids": ids})
            changed = int(result.rowcount or 0)
        else:
            with db_session() as active:
                result = active.execute(_stmt, {"value": resolved, "ids": ids})
                changed = int(result.rowcount or 0)
        if changed:
            logger.info(
                "Healed a stale Various Artists album artist",
                album_artist=resolved,
                tracks=changed,
            )
        return changed
    except Exception as exc:
        logger.debug("VA album artist heal failed", error=str(exc))
        return 0


def _normalise_va_album_artist(
    track_payloads: list[dict[str, Any]], album_artist: str,
    *, session: Any | None = None,
) -> int:
    """Repair an existing "Various Artists • HIM" album_artist to plain VA.

    The upsert deliberately preserves dirty local-authority fields, so a row
    carrying a multi-artist view string would otherwise keep it forever even
    though the incoming value is the same VA identity.
    """
    if not _has_various_artist_part(album_artist):
        return 0
    canonical = "Various Artists"
    ids = [
        str(payload.get("id"))
        for payload in track_payloads
        if payload.get("id")
    ]
    if not ids:
        return 0
    try:
        _stmt = text(
            "UPDATE tracks SET album_artist = :value "
            "WHERE CAST(id AS TEXT) IN :ids "
            "AND COALESCE(album_artist, '') <> :value"
        ).bindparams(bindparam("ids", expanding=True))
        if session is not None:
            result = session.execute(_stmt, {"value": canonical, "ids": ids})
            changed = int(result.rowcount or 0)
        else:
            with db_session() as active:
                result = active.execute(_stmt, {"value": canonical, "ids": ids})
                changed = int(result.rowcount or 0)
        if changed:
            logger.info(
                "Normalised Various Artists album artist",
                album_artist=canonical,
                tracks=changed,
            )
        return changed
    except Exception as exc:
        logger.debug("VA album artist normalisation failed", error=str(exc))
        return 0

#: Columns ``prefetch_artist_state`` must read for the per-track authority check.
#: ``local_authority_conflicts`` treats a missing key as an empty stored value,
#: so any authority field left out of the query looks like a local correction
#: that differs from a non-empty payload value. The row then stays dirty for
#: ever and re-logs the same "conflict" on every import (composer, barcode,
#: originalyear, the release MBIDs, ...).
_PREFETCH_BASE_COLUMNS: tuple[str, ...] = (
    "id", "album", "album_artist", "duration", "track_number", "year",
    "file_path", "title", "artist", "disc_number", "musicbrainz_trackid",
    "album_lookup_skip", "recording_mbid", "mbid", "navidrome_genres",
)
_PREFETCH_AUTHORITY_COLUMNS: tuple[str, ...] = tuple(
    field
    for field in sorted(LOCAL_AUTHORITY_FIELDS)
    if field not in _PREFETCH_BASE_COLUMNS
)
_PREFETCH_TRACK_COLUMNS: tuple[str, ...] = (
    _PREFETCH_BASE_COLUMNS + _PREFETCH_AUTHORITY_COLUMNS
)


def _artist_identity_clause(
    param: str,
    like_param: str,
    extra_like_params: tuple[str, ...] | list[str] = (),
) -> str:
    """SQL matching an existing row by ANY artist credit, not one exact column.

    ⭐⭐ THE PREFETCH USED TO MATCH ONLY ONE ARTIST IDENTITY
    (``LOWER(COALESCE(NULLIF(album_artist,''), artist)) = LOWER(:artist)``),
    so a row stored under a DIFFERENT credit was invisible.

    Reported: a collaboration ("RATATATA" by BABYMETAL & Electric Callboy) was
    re-imported as new on EVERY scan. Navidrome stores the album artist as the
    joined credit ``"BABYMETAL & Electric Callboy"``, which never equals the
    scanned view ``"BABYMETAL"`` — so the prefetch returned 0 rows, every skip
    gate (diff, fast-skip, fingerprint) was bypassed, and the album was
    rewritten in full forever. The same shape breaks a compilation stored as
    "Various Artists" when scanned under one contributing artist, and a
    Unicode-hyphen variant of the same name.

    Matching is now:
      * the stored album_artist OR artist equals the view, OR
      * either stored credit CONTAINS the view or one of its joined names as
        a name inside a joined credit (``album_artist LIKE '%Babymetal%'``).

    The LIKE parts only decide which rows to LOAD; the authoritative membership
    tests downstream stay exact, so a broad load cannot corrupt a row.

    ⚠️ UNICODE PUNCTUATION IS FOLDED IN SQL. A MusicBrainz-tagged file may hold
    ``blink‐182`` (U+2010) while the view is ``blink-182`` (ASCII), which no
    plain LIKE can match. ``_fold_sql(col)`` applies the same replacements the
    app's own ``normalize_unicode_punctuation`` does, so both sides compare in
    one alphabet.
    """
    folded = _fold_sql("LOWER(COALESCE(NULLIF(album_artist, ''), artist))")
    folded_a = _fold_sql("LOWER(COALESCE(artist, ''))")
    folded_al = _fold_sql("LOWER(COALESCE(album_artist, ''))")
    # ⚠️ THE CONTAINMENT PART IS ONLY A CANDIDATE NARROWER. A bare
    # ``LIKE '%va%'`` would pull "VAMPIRE" in for the view "VA", so the rows it
    # returns are re-checked by ``_credit_contains_name`` in Python — which
    # demands a whole-name, separator-bounded match. Over-loading here is
    # harmless; under-loading is the bug being fixed.
    clauses = [
        f"{folded} = {param}",
        f"{folded_a} = {param}",
        f"{folded_al} LIKE {like_param}",
        f"{folded_a} LIKE {like_param}",
    ]
    for extra in extra_like_params:
        clauses.append(f"{folded_al} LIKE {extra}")
        clauses.append(f"{folded_a} LIKE {extra}")
    return "(" + " OR ".join(clauses) + ")"


def _artist_identity_predicate(
    artist: str, *, prefix: str = "artist",
) -> tuple[str, dict[str, Any]]:
    """Return the candidate SQL clause AND its parameters for one artist view.

    A joined view (``"BABYMETAL/Electric Callboy"``) must load a row stored
    under a different separator (``"BABYMETAL & Electric Callboy"``). The full
    view never appears as a substring of the other spelling, so each component
    name gets its own LIKE candidate; Python then enforces identity.
    """
    folded = _folded_artist_param(artist)
    params: dict[str, Any] = {
        prefix: folded,
        f"{prefix}_like": _artist_like_pattern(artist),
    }
    extra_placeholders: list[str] = []
    for index, part in enumerate(_credit_parts(artist)):
        if not part or part == folded:
            continue
        key = f"{prefix}_part_{index}"
        params[key] = f"%{part}%"
        extra_placeholders.append(f":{key}")
    return (
        _artist_identity_clause(
            f":{prefix}", f":{prefix}_like", extra_placeholders,
        ),
        params,
    )


#: Characters that separate names inside one artist credit.
_CREDIT_SEPARATORS = "&;•·,/|+\n\t"
_CREDIT_SPLIT_RE = (
    r"\s*(?:[&;•·,/|+]|\bfeat\.?\b|\bft\.?\b|\band\b|\bwith\b)\s*"
)


def _credit_parts(value: Any) -> tuple[str, ...]:
    """Normalised component names of an artist credit.

    Equivalent joined credits collapse to one identity regardless of separator
    or order: ``"BABYMETAL & Electric Callboy"`` and
    ``"BABYMETAL/Electric Callboy"`` are the same act. A Various-Artists-style
    multi-artist view (``"Various Artists • HIM"``) is the VA identity.
    """
    folded = _folded_artist_param(value)
    if not folded:
        return ()
    if _has_various_artist_part(value):
        return ("various artists",)
    parts = re.split(_CREDIT_SPLIT_RE, folded, flags=re.IGNORECASE)
    return tuple(sorted({part.strip() for part in parts if part.strip()}))


def _credit_same_identity(left: Any, right: Any) -> bool:
    """True when two credits name the SAME act — ownership, not contribution."""
    left_parts = _credit_parts(left)
    right_parts = _credit_parts(right)
    return bool(left_parts) and left_parts == right_parts


def _credit_contains_name(credit: Any, name: Any) -> bool:
    """True when *credit* holds *name* as a WHOLE name, not as a substring.

    ``"BABYMETAL & Electric Callboy"`` contains ``"BABYMETAL"``; ``"VAMPIRE"``
    does NOT contain ``"VA"``; ``"Bad Omens"`` does NOT contain ``"Bad"``. The
    credit is split on the separators Navidrome uses to join names, and the
    comparison is folded + case-insensitive so a Unicode hyphen cannot split
    one name into two. Equivalent joined credits match as one identity too.
    """
    wanted = _folded_artist_param(name)
    if not wanted:
        return False
    text = _folded_artist_param(credit)
    if not text:
        return False
    if text == wanted or _credit_same_identity(credit, name):
        return True
    parts = re.split(_CREDIT_SPLIT_RE, text, flags=re.IGNORECASE)
    return any(part.strip() == wanted for part in parts if part.strip())


#: The Unicode punctuation the app folds to ASCII (see
#: ``helpers.normalization_service.UNICODE_PUNCT_MAP``). Only the characters that
#: can appear INSIDE an artist name matter here.
_FOLD_SQL_PAIRS: tuple[tuple[str, str], ...] = (
    ("\u2010", "-"), ("\u2011", "-"), ("\u2012", "-"),
    ("\u2013", "-"), ("\u2014", "-"), ("\u2015", "-"),
    ("\u2018", "'"), ("\u2019", "'"), ("\u201a", "'"), ("\u201b", "'"),
    ("\u201c", '"'), ("\u201d", '"'), ("\u2032", "'"), ("\u2033", '"'),
    ("\u00a0", " "),
)


def _fold_sql(expression: str) -> str:
    """``REPLACE()``-chain folding the app's Unicode punctuation to ASCII."""
    sql = expression
    for src, dst in _FOLD_SQL_PAIRS:
        # A literal quote must be doubled for SQL, or the statement is syntax-
        # invalid ("near '’': syntax error").
        _src = src.replace("'", "''")
        _dst = dst.replace("'", "''")
        sql = f"REPLACE({sql}, '{_src}', '{_dst}')"
    return sql


def _artist_like_pattern(artist: str) -> str:
    """A ``%name%`` LIKE pattern, folded and with the name's own wildcards escaped."""
    return f"%{_folded_artist_param(artist)}%"


def _folded_artist_param(artist: str) -> str:
    """The artist view folded to ASCII, for comparison against ``_fold_sql``."""
    name = str(artist or "").strip().lower()
    for src, dst in _FOLD_SQL_PAIRS:
        name = name.replace(src, dst)
    return name


def _get_fallback_client() -> NavidromeClient | None:
    """Return a properly configured Navidrome client from the scan service.

    Returns None when Navidrome is not configured so callers can degrade
    gracefully instead of crashing or producing malformed requests.
    """
    try:
        from services.scanning.navidrome_scan_service import get_nav_client
        return get_nav_client()
    except RuntimeError:
        return None
    except Exception:
        return None


def fetch_artist_albums(artist_id: str, client: NavidromeClient | None = None) -> list[dict[str, Any]]:
    """Fetch artist albums using an explicit client, legacy start.py helper, or fallback client."""
    if client is not None:
        return client.fetch_artist_albums(artist_id) or []

    try:
        from start import fetch_artist_albums as existing_fetch_artist_albums
        return existing_fetch_artist_albums(artist_id) or []
    except Exception:
        fb = _get_fallback_client()
        if fb:
            return fb.fetch_artist_albums(artist_id) or []
        return []


def fetch_album_tracks(album_id: str, client: NavidromeClient | None = None) -> dict[str, Any]:
    """Fetch album tracks using an explicit client, legacy start.py helper, or fallback client."""
    if client is not None:
        return client.fetch_album_tracks(album_id) or {}

    try:
        from start import fetch_album_tracks as existing_fetch_album_tracks
        return existing_fetch_album_tracks(album_id) or {}
    except Exception:
        fb = _get_fallback_client()
        if fb:
            return fb.fetch_album_tracks(album_id) or {}
        return {}


def save_to_db(track_payload: dict[str, Any]) -> None:
    """Persist a track payload through the PostgreSQL-safe tracks repository."""
    with _import_write_guard("track_upsert") as _lock_ok:
        if _lock_ok:
            upsert_track_payload(track_payload)


def detect_live_album(album_name: str) -> dict[str, bool]:
    """Return lightweight live/unplugged album context flags."""
    from services.catalog.album_classification_service import (
        is_live_or_alternate_album,
        detect_live_album_type,
    )
    is_live = is_live_or_alternate_album(album_name)
    album_type = detect_live_album_type(album_name)
    return {"is_live": is_live, "is_unplugged": album_type == "acoustic"}


def clean_navidrome_album_name(album: dict[str, Any]) -> str:
    """Return the album name as Popularr should STORE it, from a Navidrome AlbumID3.

    Navidrome's Subsonic API never hands out a bare album title: ``Album.FullName()``
    appends the ``albumversion`` tag, into which Navidrome folds Picard's
    ``musicbrainz_albumcomment`` (the MusicBrainz release DISAMBIGUATION), so
    "17: Greatest Hits" (disambiguation "1999 Album") arrives as
    "17: Greatest Hits (1999 Album)". The edition-keyword stripper cannot catch that
    free-text comment, and writing it into ``tracks.album`` glues a subtitle onto
    every track of the album on every sync.

    The version is removed FIRST (it is the OUTERMOST suffix; Navidrome appends it
    last) by matching the value the album object carries in its own ``version`` field,
    then the usual edition markers are stripped. The version itself is not lost:
    ``extract_album_metadata`` stores it in the ``albumversion`` column.
    """
    raw_name = str(album.get("name") or "")
    return strip_album_edition_marker(
        strip_appended_album_version(raw_name, album.get("version"))
    )


def compute_artist_album_diff(
    artist_name: str,
    nav_albums: list[dict[str, Any]],
) -> tuple[bool, set[str], set[str]]:
    """Compare pre-fetched Navidrome albums against current DB album names/counts.

    Returns ``(skip_artist, changed_albums, removed_albums)``.
    """
    nav_names: set[str] = set()
    nav_counts: dict[str, int] = {}
    for album in nav_albums:
        name = clean_navidrome_album_name(album)
        if name:
            nav_names.add(name)
            nav_counts[name] = int(album.get("songCount", 0) or 0)

    db_names: set[str] = set()
    db_counts: dict[str, int] = {}
    db_raw_names: set[str] = set()

    try:
        identity_clause, identity_params = _artist_identity_predicate(artist_name)
        with db_session() as session:
            result = session.execute(
                text(f"""
                    SELECT album, album_artist, artist, COUNT(*) as track_count
                    FROM tracks
                    WHERE {identity_clause}
                      AND album IS NOT NULL AND TRIM(album) <> ''
                    GROUP BY album, album_artist, artist
                """),
                identity_params,
            )
            for row in result.fetchall() or []:
                album_name = str(row[0])
                owner_credit = str(row[1] or "").strip() or str(row[2] or "").strip()
                count = int(row[3] or 0)
                if not album_name:
                    continue
                stripped_db = strip_album_edition_marker(album_name)
                # Owned rows always count. A non-owned row (guest contribution,
                # VA compilation, joined-credit collaboration) counts ONLY when
                # Navidrome lists that album for this same artist view — then it
                # is a match, not a change. When Navidrome does not list it, the
                # row is not this artist's album at all: reporting it removed
                # deleted collaboration and compilation tracks on every scan.
                if not (
                    _credit_same_identity(owner_credit, artist_name)
                    or stripped_db in nav_names
                ):
                    continue
                db_raw_names.add(album_name)
                db_names.add(stripped_db)
                db_counts[stripped_db] = db_counts.get(stripped_db, 0) + count
    except Exception as exc:
        logger.debug(
            "[NAVIDROME_SCAN] Could not query DB albums",
            artist=artist_name,
            error=str(exc),
        )
        return False, set(), set()

    changed = nav_names.symmetric_difference(db_names)
    for album in nav_names & db_names:
        if nav_counts.get(album, 0) != db_counts.get(album, 0):
            changed.add(album)

    for raw_name in db_raw_names - nav_names:
        if strip_album_edition_marker(raw_name) in nav_names:
            changed.add(strip_album_edition_marker(raw_name))

    removed = {db_name for db_name in db_names if db_name not in nav_names}
    return (not changed), changed, removed


def _has_various_artist_part(value: str) -> bool:
    """True when a multi-artist field contains a Various Artists component.

    Navidrome joins multiple album artists with ``" • "`` (e.g.
    ``"Various Artists • HIM"``). The album endpoint may return only one
    component (``"HIM"``), which used to win the resolution and made a VA
    compilation look like HIM's album.
    """
    # ``;``/``/`` may be written WITHOUT surrounding spaces
    # ("Various Artists; HIM"), which the old ``\s+...\s+`` required.
    parts = re.split(
        r"\s*[•·]+\s*|\s*[/|;]+\s*", str(value or "")
    )
    return any(
        part.strip().casefold() in VA_ALBUM_ARTIST_VARIANTS
        for part in parts
        if part.strip()
    )


def _album_artist_state_key(artist: str, album: str) -> str:
    """Scope key for the stored-album-artist slot: ONE ARTIST, ONE ALBUM.

    ⚠️⚠️ THIS USED TO BE THE ARTIST ALONE, AND THAT MISLABELLED DISCOGRAPHIES.

    Reported: *"A heap of albums are being imported as various artists even
    though they are in Navidrome under their regular artist name"* — and the
    user's own diagnosis was exact: *"It seems to be artists that also appear as
    a track artist on other various artist collections."*

    The prefetch deliberately loads rows where the artist is only a CONTRIBUTOR
    (``_artist_identity_clause`` matches the track artist too), so an artist's
    track on any VA compilation is loaded. The slot was then written per ARTIST
    — last row wins — so ONE VA compilation row set ``existing["Gorillaz"] =
    "Various Artists"``, and ``album_artist_from_sources`` returned
    "Various Artists" for EVERY Gorillaz album, including *The Mountain*, whose
    own tags and Navidrome entry both say ``albumartist: Gorillaz``.

    Scoping to (artist, album) makes the slot mean what its comment always
    claimed: whether THIS album is already stored as a compilation.
    """
    return (
        f"{str(artist or '').strip().casefold()}"
        f"|{strip_album_edition_marker(str(album or '')).strip().casefold()}"
    )


def album_artist_from_sources(
    *,
    api_album_artist: str,
    album_artist_from_artist_view: str,
    canonical_artist_name: str,
    album_name: str,
    existing_album_artists: dict[str, str],
    album_artist_from_state: str = "",
) -> str:
    """Resolve album_artist while preserving existing Various Artists-style values.

    The stored album artist is authoritative when it, or the per-track artist being
    imported, says the album IS a Various-Artists compilation. Cleaning
    "Various Artists • HIM" already picks "Various Artists", but "HIM" is truthy
    and used to win before that cleaning ran.

    ⚠️ ``existing_album_artists`` IS LOOKED UP BY ARTIST **AND** ALBUM.

    ⚠️⚠️ IT USED TO BE THE ARTIST ALONE, AND THAT MISLABELLED DISCOGRAPHIES.

    Reported: *"A heap of albums are being imported as various artists even
    though they are in Navidrome under their regular artist name"* — and the
    diagnosis was exactly right: *"It seems to be artists that also appear as a
    track artist on other various artist collections."*

    The prefetch deliberately loads rows where the artist is only a CONTRIBUTOR
    (``_artist_identity_clause`` matches the TRACK artist too), so one track on
    any VA compilation was loaded. With an artist-only key — last row wins — that
    set ``existing["Gorillaz"] = "Various Artists"``, and EVERY Gorillaz album
    resolved to VA, including *The Mountain*, whose tags and Navidrome entry both
    say ``albumartist: Gorillaz``.

    Keying by artist+album (``_album_artist_state_key``) makes the entry mean
    what this docstring always claimed: whether THIS album is a compilation. The
    rows already polluted by the old key are repaired by
    ``_heal_contaminated_va_album_artist``.

    ``album_artist_from_state`` lets the caller pass the value directly when it
    has already resolved the album (it has the album id, which the map does not).
    """
    existing_album_artist = (
        album_artist_from_state
        or existing_album_artists.get(
            _album_artist_state_key(canonical_artist_name, album_name), ""
        )
    )
    existing_is_va = _has_various_artist_part(existing_album_artist)

    if existing_is_va:
        return "Various Artists"
    # A per-track artist that IS Various Artists means this album is a
    # compilation — the tracks were filed under VA by definition.
    if _has_various_artist_part(api_album_artist) or _has_various_artist_part(
        album_artist_from_artist_view
    ):
        return "Various Artists"
    if _has_various_artist_part(canonical_artist_name):
        return "Various Artists"

    album_artist_value = (
        _clean_artist_name_for_storage(
            api_album_artist or album_artist_from_artist_view or canonical_artist_name
        )
        or canonical_artist_name
    )
    return album_artist_value


def fetch_album_tracks_safe(
    *,
    album_id: str,
    album_name: str,
    client: NavidromeClient | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Fetch tracks for one album without failing the whole artist scan."""
    try:
        album_data = fetch_album_tracks(album_id, client=client) or {}
        return album_data.get("tracks", []) or [], album_data.get("artist", "") or ""
    except Exception as err:
        logger.debug(
            "Failed to fetch tracks for album",
            album=album_name,
            error=str(err),
        )
        return [], ""


def _merge_release_tags_from_file(
    extracted: dict[str, Any],
    track: dict[str, Any],
) -> None:
    """Fill fields Navidrome holds but never echoes from the FILE itself.

    The Subsonic ``Child``/``AlbumID3`` structs are a fixed field set:
    ``osChildFromMediaFile`` exposes title, ids, ISRC, replaygain, genres/moods,
    participants, works and movements — and nothing else. Navidrome reads
    barcode, catalog number, media, script, release country/status, language,
    record label, release type and the track/disc totals into
    ``model.MediaFile.Tags`` and keeps them there.

    So importing an album whose files were tagged elsewhere (a Soulseek
    download, a Picard-tagged rip) produced a row whose album page was blank
    for exactly those fields — reported as *"the album didn't pick up the tags
    on import from Navidrome"*. The file is local and already carries them.

    Navidrome's own answer always WINS: a key that came off the wire is never
    replaced, so this only ever fills a gap. Failures are silent — an
    unreadable file degrades to "Navidrome had nothing to say", which is the
    behaviour every other field already has.
    """
    raw_path = str(track.get("path") or extracted.get("file_path") or "").strip()
    if not raw_path:
        return

    resolved = ""
    try:
        from services.metadata.tag_file_service import resolve_music_file_path

        resolved = resolve_music_file_path(raw_path) or ""
    except Exception as exc:
        logger.debug(
            "Release-tag readback: path could not be resolved",
            path=raw_path, error=str(exc),
        )
    if not resolved:
        # Navidrome hands back an ABSOLUTE path when ``ReportRealPath`` is on,
        # and ``resolve_music_file_path`` returns None for anything missing.
        try:
            if os.path.isfile(raw_path):
                resolved = raw_path
        except (OSError, ValueError):
            resolved = ""
    if not resolved:
        return

    try:
        from helpers.metadata_reader import read_release_tag_values

        file_values = read_release_tag_values(resolved)
    except Exception as exc:
        logger.debug(
            "Release-tag readback failed", path=resolved, error=str(exc),
        )
        return

    for field, value in file_values.items():
        if str(extracted.get(field) or "").strip():
            continue  # the wire already answered
        extracted[field] = value


def extract_and_backfill_track_metadata(
    *,
    navi_client: Any,
    track: dict[str, Any],
) -> tuple[dict[str, Any], str]:
    """Extract Navidrome metadata, file release tags, and writer JSON."""
    get_song = getattr(navi_client, "get_song", None)
    extracted = extract_track_metadata(track, get_song=get_song)
    _merge_release_tags_from_file(extracted, track)
    writer_json = extracted.get("writer", "[]") or "[]"
    return extracted, writer_json


def prefetch_artist_state(*, canonical_artist_name: str) -> dict[str, Any]:
    """Read existing DB state needed for one artist scan.

    Also flags albums whose stored rows are missing one of the CRITICAL
    fields the Navidrome response carries (duration, track number, year,
    file path) so the ``missing`` scan mode re-imports them.

    ⚠️ This set used to be returned EMPTY unconditionally — the old system
    built it (``old_system/deprecated/navidrome_import.py``) but the port
    dropped that half, so ``filter_missing=True`` hit
    ``should_skip_album``'s "not in albums_needing_reimport" branch and
    skipped EVERY album: the missing-fields mode silently imported nothing.
    """
    existing_track_ids: set[str] = set()
    existing_owned_track_ids: set[str] = set()
    existing_album_tracks: dict[str, set[str]] = {}
    existing_owned_album_tracks: dict[str, set[str]] = {}
    existing_album_rows: dict[str, list[dict[str, Any]]] = {}
    existing_album_lookup_skip: dict[str, bool] = {}
    existing_album_artists: dict[str, str] = {}
    albums_needing_reimport: set[str] = set()
    all_rows: list[dict[str, Any]] = []

    from services.metadata.album_lookup_skip_service import album_lookup_skip_value

    def _missing(value: Any) -> bool:
        """NULL / empty / non-positive numeric = the field never landed."""
        if value is None:
            return True
        text = str(value).strip()
        if text == "":
            return True
        try:
            return float(text) <= 0
        except ValueError:
            return False

    with db_session() as session:
        identity_clause, identity_params = _artist_identity_predicate(
            canonical_artist_name
        )
        result = session.execute(
            text(
                "SELECT "
                + ", ".join(_PREFETCH_TRACK_COLUMNS)
                + ", local_tags_written_at, metadata_dirty_for_navidrome,"
                + " navidrome_imported_at FROM tracks"
                + " WHERE " + identity_clause
            ),
            identity_params,
        )

        for row in result.fetchall() or []:
            mapping = dict(row._mapping) if hasattr(row, "_mapping") else {}
            if not mapping:
                continue
            # ⚠️ RE-CHECK THE BROAD SQL MATCH. ``LIKE '%va%'`` (a candidate
            # narrower) also returns "VAMPIRE"; only a whole-name, credit-bounded
            # match belongs to this artist's scope. Dropping the extras here is
            # what keeps ``existing_album_artists`` correct.
            # ``_credit_contains_name`` also returns True for an exact match, so
            # one test covers both the equality and the containment cases.
            if not (
                _credit_contains_name(mapping.get("album_artist"), canonical_artist_name)
                or _credit_contains_name(mapping.get("artist"), canonical_artist_name)
            ):
                continue
            track_id = mapping.get("id")
            album = mapping.get("album")
            album_artist = mapping.get("album_artist")
            owner_credit = str(album_artist or "").strip() or str(
                mapping.get("artist") or ""
            ).strip()
            is_owned = _credit_same_identity(owner_credit, canonical_artist_name)
            row_dict = {
                "id": str(track_id) if track_id else "",
                "album": str(album or ""),
                "album_artist": str(album_artist or ""),
                "title": mapping.get("title") or "",
                "artist": mapping.get("artist") or "",
                "duration": mapping.get("duration"),
                "track_number": mapping.get("track_number"),
                "disc_number": mapping.get("disc_number"),
                "year": mapping.get("year"),
                "file_path": mapping.get("file_path") or "",
                "musicbrainz_trackid": mapping.get("musicbrainz_trackid") or "",
                "recording_mbid": mapping.get("recording_mbid") or "",
                "mbid": mapping.get("mbid") or "",
                "navidrome_genres": mapping.get("navidrome_genres") or "",
                "album_lookup_skip": mapping.get("album_lookup_skip") or "",
                "local_tags_written_at": mapping.get("local_tags_written_at"),
                "metadata_dirty_for_navidrome": bool(
                    mapping.get("metadata_dirty_for_navidrome")
                ),
                "navidrome_imported_at": mapping.get("navidrome_imported_at"),
            }
            # Authority fields must be present in the row even when empty, or
            # the comparison reads them as "" and flags a permanent conflict.
            for _field in _PREFETCH_AUTHORITY_COLUMNS:
                row_dict[_field] = mapping.get(_field)
            all_rows.append(row_dict)

            if track_id:
                existing_track_ids.add(str(track_id))
                if is_owned:
                    existing_owned_track_ids.add(str(track_id))
            if album and track_id:
                album_key = strip_album_edition_marker(str(album))
                existing_album_tracks.setdefault(album_key, set()).add(str(track_id))
                if is_owned:
                    existing_owned_album_tracks.setdefault(album_key, set()).add(
                        str(track_id)
                    )
                existing_album_rows.setdefault(album_key, []).append(row_dict)
                if album_lookup_skip_value(row_dict):
                    existing_album_lookup_skip[album_key] = True
            if album and album_artist:
                # ⚠️⚠️ KEYED BY (ARTIST, ALBUM) — NOT BY ARTIST ALONE.
                #
                # This slot used to be ``existing_album_artists[artist]``, "last
                # row wins". The prefetch loads rows where the artist is only a
                # CONTRIBUTOR (see ``_artist_identity_clause``), so one track on
                # any "Various Artists" compilation set this artist's slot to
                # "Various Artists" — and then EVERY album of theirs resolved to
                # "Various Artists", even though Navidrome and their own tags
                # name the real artist. Reported: "a heap of albums are being
                # imported as various artists", and the diagnosis "artists that
                # also appear as a track artist on other various artist
                # collections" was exactly right.
                #
                # ``_album_artist_state_key`` makes the entry mean what it always
                # claimed to: whether THIS album is stored as a compilation.
                existing_album_artists[
                    _album_artist_state_key(canonical_artist_name, album)
                ] = str(album_artist)
            # Any critical field still empty → this album needs a re-import
            # when ``filter_missing`` is on (all four ARE on the wire, so a
            # re-import genuinely fills them).
            if album and any(
                _missing(row_dict.get(field))
                for field in ("duration", "track_number", "year", "file_path")
            ):
                albums_needing_reimport.add(strip_album_edition_marker(str(album)))

    existing_album_fingerprints = {
        album_key: db_album_fingerprint(rows)
        for album_key, rows in existing_album_rows.items()
    }
    existing_album_dirty = {
        album_key: any(bool(row.get("metadata_dirty_for_navidrome")) for row in rows)
        for album_key, rows in existing_album_rows.items()
    }
    by_path, by_mbid = build_existing_indexes(all_rows)

    return {
        "existing_track_ids": existing_track_ids,
        "existing_owned_track_ids": existing_owned_track_ids,
        "navidrome_track_ids": set(),
        "existing_album_tracks": existing_album_tracks,
        "existing_owned_album_tracks": existing_owned_album_tracks,
        "existing_album_rows": existing_album_rows,
        "existing_album_lookup_skip": existing_album_lookup_skip,
        "existing_album_artists": existing_album_artists,
        "existing_album_fingerprints": existing_album_fingerprints,
        "existing_album_dirty": existing_album_dirty,
        "existing_by_path": by_path,
        "existing_by_mbid": by_mbid,
        "known_rows_by_id": {row["id"]: row for row in all_rows if row.get("id")},
        "albums_needing_reimport": albums_needing_reimport,
    }


def scan_artist_to_db(
    artist_name: str,
    artist_id: str,
    verbose: bool = False,
    force: bool = False,
    filter_missing: bool = False,
    processed_artists: int = 0,
    total_artists: int = 0,
    album_filter: str | None = None,
    progress_file: str | None = None,
    progress_scan_type: str | None = None,
    diff_mode: bool = False,
    client: NavidromeClient | None = None,
    allow_cleanup: bool = True,
    freshness_verified: bool | None = None,
    freshness_status: dict[str, Any] | None = None,
    dedupe_albums: bool = False,
    scan_marker: str | None = None,
):
    """Scan one Navidrome artist and upsert local PostgreSQL track rows efficiently."""

    if not artist_id:
        logger.warning("[NAVIDROME_SCAN] No artist_id", artist=artist_name)
        return None

    canonical_artist_name = (
        "Various Artists"
        if _has_various_artist_part(artist_name)
        else (_clean_artist_name_for_storage(artist_name) or artist_name)
    )
    _fast_skip_unchanged = _fast_skip_unchanged_albums_enabled()
    log_unified(
        f"[NAVIDROME_IMPORT] Importing artist: {canonical_artist_name} "
        f"(view={artist_name}, artist_id={artist_id or 'none'}, force={force}, "
        f"processed={processed_artists})"
    )
    active_client = client

    # Direct callers (album page, targeted pipeline, library sync) do not go
    # through run_navidrome_import_scan's freshness gate. Prove the remote
    # state before reading it. A client without scan capability is legacy/test
    # only; the verified import pipeline always passes freshness_verified=True.
    if freshness_verified is None:
        _freshness_client = client or _get_fallback_client()
        if _freshness_client is not None and hasattr(
            _freshness_client, "trigger_and_wait_for_scan"
        ):
            from services.scanning.pipelines.navidrome_pipeline import (
                sync_remote_navidrome_before_import,
            )
            from services.scanning.scan_state import get_scan_checkpoint_path

            _freshness_status = (
                freshness_status if isinstance(freshness_status, dict) else {}
            )
            if not sync_remote_navidrome_before_import(
                _freshness_client,
                checkpoint_file=get_scan_checkpoint_path("navidrome_scan"),
                use_dirty_state=True,
                album_filter=album_filter,
                status_out=_freshness_status,
            ):
                _defer_reason = str(
                    _freshness_status.get("reason") or "remote scan not verified"
                )
                log_unified(
                    f"Navidrome Import - DEFERRED for '{artist_name}' "
                    f"({_defer_reason}); local metadata preserved"
                )
                return {
                    "deferred": True,
                    "reason": _defer_reason,
                    "soft_defer": bool(_freshness_status.get("soft_defer")),
                }

    try:
        _phase_started = time.monotonic()
        state = prefetch_artist_state(canonical_artist_name=canonical_artist_name)

        existing_track_ids = state["existing_track_ids"]
        existing_owned_track_ids = state.get(
            "existing_owned_track_ids", existing_track_ids
        )
        navidrome_track_ids = state["navidrome_track_ids"]
        existing_album_tracks = state["existing_album_tracks"]
        existing_owned_album_tracks = state.get(
            "existing_owned_album_tracks", existing_album_tracks
        )
        existing_album_rows = state["existing_album_rows"]
        existing_album_lookup_skip = state.get("existing_album_lookup_skip", {})
        existing_album_artists = state["existing_album_artists"]
        albums_needing_reimport = state["albums_needing_reimport"]
        existing_album_fingerprints = state["existing_album_fingerprints"]
        existing_album_dirty = state["existing_album_dirty"]
        existing_by_path = state["existing_by_path"]
        existing_by_mbid = state["existing_by_mbid"]
        known_rows_by_id = state["known_rows_by_id"]
        _adopted_ids = False
        _metadata_conflict_count = 0
        _ambiguous_old_ids: set[str] = set()
        _failed_album_names: list[str] = []

        # The import preamble below is silent by design (it only logs when it
        # actually changes rows), so a large catalogue made the dashboard show
        # "Step 1/3: Navidrome import ..." and then nothing for minutes — which
        # looks identical to a hung scan.  Emit a phase line per step so the
        # operator can tell a slow import from a stuck one.
        log_unified(
            f"[NAVIDROME_IMPORT] Prefetch complete for '{artist_name}' in "
            f"{time.monotonic() - _phase_started:.1f}s — "
            f"{len(existing_track_ids)} known track(s), "
            f"{len(existing_album_tracks)} known album(s) in DB"
        )

        _phase_started = time.monotonic()
        with _import_write_guard(
            "artist_row_normalisation", artist=artist_name
        ) as _lock_ok:
            if _lock_ok:
                normalize_existing_artist_rows_safe(
                    artist_name=artist_name,
                    canonical_artist_name=canonical_artist_name,
                )
                sanitize_artist_rows_safe(canonical_artist_name=canonical_artist_name)
        log_unified(
            f"[NAVIDROME_IMPORT] Normalised local rows for '{artist_name}' in "
            f"{time.monotonic() - _phase_started:.1f}s"
        )

        # Single fetch for artist albums from Navidrome
        _phase_started = time.monotonic()
        albums = fetch_artist_albums(artist_id, client=active_client) or []
        log_unified(
            f"[NAVIDROME_IMPORT] Fetched {len(albums)} album(s) for '{artist_name}' "
            f"from Navidrome in {time.monotonic() - _phase_started:.1f}s"
        )

        if not albums:
            log_unified(
                f"Navidrome Import - {artist_name}: Navidrome returned no albums — "
                "skipping import and stale-track cleanup (existing local tracks "
                "preserved). Check Navidrome connectivity / artist mapping."
            )
            logger.warning(
                "[NAVIDROME_SCAN] fetch_artist_albums returned empty — skipping import + cleanup to avoid deleting existing tracks",
                artist=artist_name,
            )
            if existing_track_ids:
                return {
                    "success": False,
                    "changed": False,
                    "reason": "no_albums_for_known_artist",
                    "metadata_conflicts": 0,
                }
            return {
                "success": True,
                "changed": False,
                "reason": "empty_artist",
                "metadata_conflicts": 0,
            }

        changed_album_names: set[str] | None = None
        removed_album_names: set[str] = set()

        if diff_mode and not force and not album_filter and not filter_missing:
            skip_artist, changed_album_names, removed_album_names = compute_artist_album_diff(
                canonical_artist_name,
                albums,
            )
            if skip_artist:
                return {"changed": False, "changed_albums": 0}

            # A DB album that differs from a Navidrome album ONLY by an
            # appended edition/version marker is the SAME album under a new
            # name — a re-home, not a removal. Navidrome keeps the same song
            # ids across a rename, so those ids are still alive under the new
            # name and must never be deleted by the removed-album cleanup (they
            # are keyed by the OLD name, which now looks "removed"). A rename
            # that is not in `changed_album_names` is skipped by the album loop
            # and so never reaches `navidrome_track_ids` — seed the live set
            # here, from the DB ids of any album that reduces to a nav name
            # under the version/edition strippers.
            cleaned_nav_names = set(clean_navidrome_album_name(a) for a in albums)
            for _db_raw, _db_ids in existing_album_tracks.items():
                if not _db_ids:
                    continue
                _cleaned = strip_appended_album_version(
                    strip_album_edition_marker(_db_raw), None
                )
                if _cleaned in cleaned_nav_names:
                    navidrome_track_ids |= _db_ids

        _album_name_counts: dict[str, int] = {}
        for _album in albums:
            _name = clean_navidrome_album_name(_album)
            if _name:
                _album_name_counts[_name] = _album_name_counts.get(_name, 0) + 1
        duplicate_album_names = {
            _name for _name, _count in _album_name_counts.items() if _count > 1
        }

        # Album names that collide once edition markers are stripped share ONE
        # cached id set (``existing_album_tracks`` is keyed by the stripped
        # name).  Cleaning each entry individually would make the colliding
        # entries delete each other's tracks.  Skipping the cleanup entirely —
        # the previous behaviour — stranded genuinely deleted tracks in these
        # albums forever, so the cleanup is DEFERRED and run once over the
        # UNION of every colliding entry's Navidrome ids.
        #
        # The union is only trustworthy when EVERY entry of that name had its
        # tracks fetched: an entry skipped before the fetch contributes no ids,
        # and running the union anyway would delete that entry's live tracks.
        duplicate_entry_totals: dict[str, int] = {
            _name: _count
            for _name, _count in _album_name_counts.items()
            if _name in duplicate_album_names
        }
        duplicate_fetched_counts: dict[str, int] = {}
        duplicate_nav_ids: dict[str, set[str]] = {}
        duplicate_cached_ids: dict[str, set[str]] = {}

        navi_client = active_client or _get_fallback_client()
        _album_states = load_album_states(
            str(album.get("id") or "") for album in albums
        )
        _fast_skip_album_ids: set[str] = set()
        if not force and _fast_skip_unchanged and scan_marker:
            for _album in albums:
                _album_id = str(_album.get("id") or "").strip()
                _album_name = clean_navidrome_album_name(_album)
                if not _album_id or not _album_name:
                    continue
                _cached = existing_album_tracks.get(_album_name, set())
                if can_fast_skip_album(
                    _album_states.get(_album_id),
                    _album,
                    cached_ids=_cached,
                    scan_marker=scan_marker,
                    album_dirty=existing_album_dirty.get(_album_name, False),
                    needs_reimport=_album_name in albums_needing_reimport,
                ):
                    _fast_skip_album_ids.add(_album_id)
                    navidrome_track_ids |= _cached
                    logger.debug(
                        "Fast-skipping unchanged album (summary + scan marker)",
                        artist=artist_name,
                        album=_album_name,
                        tracks=len(_cached),
                    )

        # ── Parallel album-tracklist prefetch ──────────────────────────────
        # The exact unchanged-album decision needs each album's tracks. Fetching
        # them one-by-one is the dominant wall-clock cost of a large full
        # import. Fetch the albums that will actually be considered in
        # parallel, then the loop below consumes the cached result. The exact
        # fingerprint skip still avoids all metadata work for unchanged albums.
        _prefetched_album_tracks: dict[str, tuple[list[dict[str, Any]], str]] = {}
        _album_workers = _album_fetch_workers()
        if _album_workers > 1:
            _to_fetch: list[tuple[str, str]] = []
            _seen_prefetch_ids: set[str] = set()
            for _album in albums:
                _prefetch_id = str(_album.get("id") or "").strip()
                _prefetch_name = clean_navidrome_album_name(_album)
                if (
                    not _prefetch_id
                    or not _prefetch_name
                    or _prefetch_id in _seen_prefetch_ids
                    or _prefetch_id in _fast_skip_album_ids
                ):
                    continue
                if should_skip_album(
                    album_name=_prefetch_name,
                    album_filter=album_filter,
                    filter_missing=filter_missing,
                    albums_needing_reimport=albums_needing_reimport,
                    diff_mode=diff_mode,
                    changed_album_names=changed_album_names,
                ):
                    continue
                _seen_prefetch_ids.add(_prefetch_id)
                _to_fetch.append((_prefetch_id, _prefetch_name))

            if len(_to_fetch) > 1:
                _prefetch_started = time.monotonic()
                log_unified(
                    f"[NAVIDROME_IMPORT] Prefetching {len(_to_fetch)} album "
                    f"tracklist(s) for '{artist_name}' with {_album_workers} worker(s)"
                )
                try:
                    with ThreadPoolExecutor(max_workers=_album_workers) as _pool:
                        _futures = {
                            _pool.submit(
                                fetch_album_tracks_safe,
                                album_id=_album_id,
                                album_name=_album_name,
                                client=navi_client,
                            ): _album_id
                            for _album_id, _album_name in _to_fetch
                        }
                        for _future in as_completed(_futures):
                            _album_id = _futures[_future]
                            try:
                                _prefetched_album_tracks[_album_id] = _future.result()
                            except Exception as _fetch_exc:
                                logger.debug(
                                    "Album tracklist prefetch failed",
                                    artist=artist_name,
                                    album_id=_album_id,
                                    error=str(_fetch_exc),
                                )
                except Exception as _prefetch_exc:
                    logger.debug(
                        "Album tracklist prefetch pool failed",
                        artist=artist_name,
                        error=str(_prefetch_exc),
                    )
                log_unified(
                    f"[NAVIDROME_IMPORT] Album tracklist prefetch for "
                    f"'{artist_name}' finished in "
                    f"{time.monotonic() - _prefetch_started:.1f}s"
                )

        _albums_matched_filter = 0
        #: Unchanged albums skipped by the fingerprint cache. Counted so the
        #: end-of-artist line can explain an index that has no "Importing album"
        #: line without flooding the log with one line per unchanged album.
        _cached_skip_count = 0
        #: Albums this artist actually re-imported (passed every skip gate).
        #: Read with ``_cached_skip_count`` / ``_fast_skip_album_ids`` by the
        #: pipeline to report how much of a "delta" run was real work.
        _albums_reimported = 0
        # Set False if a stop request breaks the loop: the live-id set below
        # would then be INCOMPLETE (albums never fetched), and running the
        # removed-album cleanup off it would delete tracks that are still in
        # Navidrome. A partial import must never declare an album removed.
        _album_loop_completed = True
        for album_index, album in enumerate(albums, 1):
            album_name = clean_navidrome_album_name(album)

            if progress_file and is_stop_requested(progress_file):
                log_unified(f"Navidrome Import - Stop requested — import halted for '{artist_name}'")
                _album_loop_completed = False
                break

            if should_skip_album(
                album_name=album_name,
                album_filter=album_filter,
                filter_missing=filter_missing,
                albums_needing_reimport=albums_needing_reimport,
                diff_mode=diff_mode,
                changed_album_names=changed_album_names,
            ):
                # ⭐ A skipped index used to vanish from the log entirely: the
                # report saw 1,2,3,5,6 and could not tell what happened to 4.
                log_unified(
                    f"[NAVIDROME_IMPORT] {artist_name}: skipped album "
                    f"{album_index}/{len(albums)} '{album_name or '?'}' "
                    "(album filter / nothing to import)"
                )
                continue

            album_id = album.get("id")
            if not album_id:
                log_unified(
                    f"[NAVIDROME_IMPORT] {artist_name}: skipped album "
                    f"{album_index}/{len(albums)} '{album_name or '?'}' "
                    "(no Navidrome album id)"
                )
                continue
            if dedupe_albums and not _claim_album_id(str(album_id)):
                logger.debug(
                    "Skipping album entry already imported for another artist view",
                    artist=artist_name,
                    album=album_name,
                    album_id=album_id,
                )
                log_unified(
                    f"[NAVIDROME_IMPORT] {artist_name}: skipped album "
                    f"{album_index}/{len(albums)} '{album_name or '?'}' "
                    "(already imported under another artist view)"
                )
                continue

            _albums_matched_filter += 1

            # Fast-skip decision was taken before the prefetch, using the
            # persisted album summary + the Navidrome scan marker.
            if str(album_id) in _fast_skip_album_ids:
                # ⚠️ ``existing_album_tracks`` is keyed by the STRIPPED album
                # name (see the prefetch), so looking it up with the raw one
                # missed whenever an edition marker was present — the track ids
                # then fell out of ``navidrome_track_ids`` and the cleanup below
                # treated them as removed from Navidrome.
                navidrome_track_ids |= existing_album_tracks.get(
                    strip_album_edition_marker(str(album_name)), set()
                )
                continue

            album_context = detect_live_album(album_name)
            _prefetched_entry = _prefetched_album_tracks.get(str(album_id))
            if _prefetched_entry is not None:
                tracks, api_album_artist = _prefetched_entry
            else:
                tracks, api_album_artist = fetch_album_tracks_safe(
                    album_id=album_id,
                    album_name=album_name,
                    client=navi_client,
                )

            if dedupe_albums:
                _content_ids = {
                    str(track.get("id"))
                    for track in tracks
                    if track.get("id")
                }
                if not _claim_album_content(album_name, _content_ids):
                    logger.debug(
                        "Skipping duplicate album content from another artist view",
                        artist=artist_name,
                        album=album_name,
                        album_id=album_id,
                        tracks=len(_content_ids),
                    )
                    log_unified(
                        f"[NAVIDROME_IMPORT] {artist_name}: skipped album "
                        f"{album_index}/{len(albums)} '{album_name or '?'}' "
                        f"({len(_content_ids)} track(s) already imported under "
                        "another artist view)"
                    )
                    continue

            for track in tracks:
                if track.get("id"):
                    navidrome_track_ids.add(track.get("id"))

            # ── Navidrome ID reconciliation ───────────────────────────────
            # Navidrome can re-encode IDs (0.64) or re-adopt a row for the same
            # file. Importing the new ID as a brand-new row would leave the old
            # row stale and lose every Popularr-owned enrichment. Adopt only
            # on strong identity evidence: exact file path, or MBID + title +
            # artist corroboration. Never by title alone.
            album_artist_value = album_artist_from_sources(
                api_album_artist=api_album_artist,
                album_artist_from_artist_view=album.get("artist", "") or "",
                canonical_artist_name=canonical_artist_name,
                album_name=album_name,
                existing_album_artists=existing_album_artists,
            )
            logger.info(
                "Importing album",
                album_index=album_index,
                album_total=len(albums),
                album=album_name,
                artist=album_artist_value,
                view_artist=(
                    artist_name
                    if str(artist_name) != str(album_artist_value)
                    else None
                ),
            )
            log_unified(
                f"Navidrome Import - {album_artist_value} - Album "
                f"{album_index}/{len(albums)}: {album_name}"
            )
            # ⭐ THE IDS NAVI DROME STILL SERVES FOR THIS ALBUM. A duplicate file
            # (same artist/album/title, different name) has its own id in this
            # list, so the id of the file it might "adopt" is ALSO here — and
            # adoption must be refused in that case (see
            # ``find_adoptable_track_id``).
            #
            # ⚠️ DELIBERATELY ALBUM-SCOPED, not the run-wide
            # ``navidrome_track_ids``: that set is seeded with DB ids from
            # skipped/renamed albums, so a row this album legitimately MOVED
            # would look "live" and lose its adoption (orphaning its stars and
            # genres). The current album's live list is the precise signal, and
            # the reported case — a duplicate with the same artist, album and
            # title — lives in the same album.
            _live_navidrome_ids = {
                str(_t.get("id")) for _t in tracks if _t.get("id")
            }
            for track in tracks:
                new_id = str(track.get("id") or "").strip()
                if not new_id or new_id in existing_track_ids:
                    continue
                match = find_adoptable_track_id(
                    track,
                    album_name=album_name,
                    album_artist=album_artist_value,
                    by_path=existing_by_path,
                    by_mbid=existing_by_mbid,
                    live_ids=_live_navidrome_ids,
                )
                if not match:
                    # If several existing rows share this exact file path, do
                    # not guess which one is the new ID. Preserve those rows
                    # from stale cleanup and leave the ambiguity for review.
                    _path_matches: set[str] = set()
                    for _key in path_keys(track.get("path") or track.get("file_path")):
                        for _old in existing_by_path.get(_key, []):
                            if _old and _old != new_id:
                                _path_matches.add(str(_old))
                    if len(_path_matches) > 1:
                        _ambiguous_old_ids.update(_path_matches)
                        logger.warning(
                            "[NAVIDROME_IMPORT] ambiguous ID reconciliation — "
                            "preserving existing rows instead of deleting them",
                            new_id=new_id,
                            candidates=sorted(_path_matches)[:8],
                            album=album_name,
                        )
                    _mbid = str(
                        track.get("musicBrainzId")
                        or track.get("musicbrainz_trackid")
                        or track.get("recording_mbid")
                        or track.get("mbid")
                        or ""
                    ).strip().casefold()
                    if _mbid:
                        _mbid_candidates = {
                            str(row.get("id"))
                            for row in existing_by_mbid.get(_mbid, [])
                            if row.get("id") and str(row.get("id")) != new_id
                        }
                        if _mbid_candidates:
                            _ambiguous_old_ids.update(_mbid_candidates)
                    continue
                old_id, match_reason = match
                if _navidrome_song_is_live(navi_client, old_id):
                    _ambiguous_old_ids.add(str(old_id))
                    logger.info(
                        "[NAVIDROME_IMPORT] Refused Navidrome ID adoption — old ID is still live in Navidrome",
                        old_id=old_id,
                        new_id=new_id,
                        match_reason=match_reason,
                        album=album_name,
                        artist=artist_name,
                    )
                    continue
                with _import_write_guard(
                    "track_id_adoption", artist=artist_name, album=album_name
                ) as _lock_ok:
                    _adopted_ok = bool(
                        _lock_ok and adopt_navidrome_track_id(old_id, new_id)
                    )
                if not _adopted_ok:
                    # Adoption failed (e.g. the new ID already exists). Do not
                    # let stale cleanup delete a row we could not reconcile.
                    _ambiguous_old_ids.add(str(old_id))
                    continue
                _adopted_ids = True
                existing_track_ids.discard(old_id)
                existing_track_ids.add(new_id)
                for _ids in existing_album_tracks.values():
                    if old_id in _ids:
                        _ids.discard(old_id)
                        _ids.add(new_id)
                _row = known_rows_by_id.pop(old_id, None)
                if _row is not None:
                    _row["id"] = new_id
                    known_rows_by_id[new_id] = _row
                for _path_key, _ids in existing_by_path.items():
                    if old_id in _ids:
                        existing_by_path[_path_key] = [
                            new_id if value == old_id else value for value in _ids
                        ]
                logger.info(
                    "[NAVIDROME_IMPORT] track ID adopted",
                    old_id=old_id, new_id=new_id, match=match_reason,
                    artist=artist_name, album=album_name,
                )
                log_unified(
                    f"[NAVIDROME_IMPORT] Adopted changed Navidrome ID for "
                    f"'{album_name}' ({match_reason}): {old_id} → {new_id}"
                )

            if album_name in existing_album_rows:
                existing_album_fingerprints[album_name] = db_album_fingerprint(
                    existing_album_rows[album_name]
                )

            # Record this entry's ids for the deferred colliding-name cleanup.
            # Counted straight after the fetch — before any skip decision — so
            # an entry skipped as "cached" still contributes its live ids.
            if album_name in duplicate_entry_totals:
                duplicate_fetched_counts[album_name] = (
                    duplicate_fetched_counts.get(album_name, 0) + 1
                )
                duplicate_nav_ids.setdefault(album_name, set()).update(
                    track.get("id") for track in tracks if track.get("id")
                )

            cached_ids_for_album = existing_album_tracks.get(album_name, set())
            if album_name in duplicate_entry_totals:
                duplicate_cached_ids[album_name] = cached_ids_for_album
            album_needs_reimport = album_name in albums_needing_reimport

            _incoming_fingerprint = navidrome_album_fingerprint(
                tracks, album_name=album_name, album_artist=album_artist_value,
            )
            _cached_fingerprint = existing_album_fingerprints.get(album_name)
            _fingerprint_equal = bool(
                _cached_fingerprint
                and _incoming_fingerprint
                and _cached_fingerprint == _incoming_fingerprint
            )
            # A bare fingerprint_equal=False told nobody WHY the album was
            # re-imported. Name the differing fields, split by ownership, so a
            # self-generated managed-field change is distinguishable from a real
            # source edit at a glance.
            if not _fingerprint_equal and existing_album_rows.get(album_name):
                try:
                    _diff = album_fingerprint_diff(
                        tracks,
                        existing_album_rows.get(album_name, []),
                        album_name=album_name,
                        album_artist=album_artist_value,
                    )
                    logger.info(
                        "Album fingerprint mismatch",
                        artist=album_artist_value,
                        album=album_name,
                        source_fields=_diff.get("source", []),
                        managed_fields=_diff.get("managed", []),
                        track_ids_changed=len(_diff.get("track_ids", [])),
                        dirty=bool(existing_album_dirty.get(album_name, False)),
                    )
                except Exception as _diff_exc:
                    logger.debug(
                        "Album fingerprint diff failed",
                        album=album_name,
                        error=str(_diff_exc),
                    )

            # ⭐ THE RELEASE ID LIVES ON THE ALBUM OBJECT, NOT ON ITS SONGS.
            # The per-song fingerprint therefore cannot see a re-grouped album:
            # Navidrome merges the corrected files (its album `musicBrainzId`
            # becomes the new release), every song still looks identical, the
            # album was skipped, the DB kept the OLD release id, and the next
            # file-tag sync wrote that old id back over the corrected files —
            # the reported "Navidrome showed it merged, ~30 minutes later split
            # again". A changed album identity must always re-import.
            _incoming_album_mbid = str(album.get("musicBrainzId") or "").strip().casefold()
            _db_album_mbids = {
                str(
                    row.get("musicbrainz_album_mbid")
                    or row.get("musicbrainz_albumid")
                    or ""
                ).strip().casefold()
                for row in existing_album_rows.get(album_name, [])
            }
            _db_album_mbids.discard("")
            _album_identity_changed = bool(
                _incoming_album_mbid
                and _db_album_mbids
                and _incoming_album_mbid not in _db_album_mbids
            )

            if should_skip_cached_album(
                artist_name=artist_name,
                album_name=album_name,
                tracks=tracks,
                cached_ids_for_album=cached_ids_for_album,
                force=force,
                album_needs_reimport=album_needs_reimport,
                verbose=verbose,
                metadata_fingerprint_equal=_fingerprint_equal,
                album_metadata_dirty=existing_album_dirty.get(album_name, False),
                album_identity_changed=_album_identity_changed,
            ):
                # ``navidrome_album_state`` is import bookkeeping, not catalogue
                # identity: it is read/written only by this import and nobody
                # else. Holding the catalogue lock for it made a slow DB insert
                # block every other mutation for 30-40s (the reported
                # ``album_state`` long-hold warnings).
                save_album_state(
                    album=album,
                    album_key=album_name,
                    track_ids=[
                        track.get("id") for track in tracks if track.get("id")
                    ],
                    metadata_fingerprint=_incoming_fingerprint,
                    scan_marker=scan_marker,
                )
                _cached_skip_count += 1
                continue

            _albums_reimported += 1
            album_mbids_seen: set[str] = set()
            _album_payloads: list[dict[str, Any]] = []
            _confirmed_ids: list[str] = []
            _seen_ids: list[str] = []
            _dirty_conflicts: list[tuple[str, list[str], dict[str, Any]]] = []

            # ⭐ IS THIS ACTUALLY A MULTI-DISC RELEASE? ASK THE ALBUM, NOT THE FILE.
            #
            # ``build_track_payload`` decides whether to clear a "disc 1" using
            # the ``disctotal`` TAG. A Soulseek rip of a single-disc album
            # usually carries ``discnumber=1`` and NO ``disctotal`` at all, so
            # the total came back 0, the "clear it" branch never ran, and every
            # such album imported with a disc number of 1 on a one-disc release
            # — which is what makes Navidrome mislabel it ("disc 1 and disc 0").
            #
            # The album's own track list settles it without guessing: if any
            # track reports disc 2 or higher, the release really is multi-disc
            # and a genuine "disc 1" must be kept. Otherwise disc 1 carries no
            # information and is cleared, whether or not a tag said so.
            _album_disc_numbers = {
                disc_number_int(track.get("discNumber"))
                for track in tracks
                if track.get("discNumber") is not None
            }
            _album_multi_disc = any(n >= 2 for n in _album_disc_numbers)

            # A custom ("Do not search album release") compilation has no MB
            # release. Navidrome may still expose a stale MusicBrainzId from an
            # old file tag; copying it back here is how a deleted release ID
            # reappeared after the next import/refresh.
            _skip_album_release = bool(existing_album_lookup_skip.get(album_name))
            if not _skip_album_release:
                try:
                    from services.metadata.album_lookup_skip_service import (
                        album_lookup_skip,
                    )

                    _skip_album_release = album_lookup_skip(
                        album_artist_value or artist_name, album_name
                    )
                except Exception:
                    pass

            for track in tracks:
                if not track.get("id"):
                    continue

                extracted, writer_json = extract_and_backfill_track_metadata(
                    navi_client=navi_client,
                    track=track,
                )

                payload = build_track_payload(
                    track=track,
                    extracted=extracted,
                    album_track_count=len(tracks),
                    album_name=album_name,
                    album_artist_value=album_artist_value,
                    album_context=album_context,
                    canonical_artist_name=canonical_artist_name,
                    writer_json=writer_json,
                    is_new_track=track.get("id") not in cached_ids_for_album,
                    # Navidrome carries the release MBID on the ALBUM object
                    # (`musicBrainzId` on AlbumID3 = mf.MbzAlbumID), not on
                    # the song children — without it every track payload
                    # carried "" and the upsert wiped the stored value.
                    album_mbid=(
                        ""
                        if _skip_album_release
                        else str(album.get("musicBrainzId") or "").strip()
                    ),
                    # Record labels / release type / original dates: the
                    # album object carries them, the song children never do.
                    album_tags=extract_album_metadata(album),
                    album_multi_disc=_album_multi_disc,
                )
                if _skip_album_release:
                    for _id_field in (
                        "musicbrainz_album_mbid",
                        "musicbrainz_albumid",
                        "musicbrainz_releasegroupid",
                    ):
                        payload[_id_field] = ""
                    # The flag is album-wide on the tracks table. Carry it on
                    # every written row so a re-added or newly inserted track
                    # keeps the user's "Do not search album release" setting.
                    payload["album_lookup_skip"] = "1"

                album_mbid = str(payload.get("musicbrainz_album_mbid") or "").strip()
                if album_mbid:
                    album_mbids_seen.add(album_mbid)

                _tid = str(payload.get("id") or "").strip()
                _existing = known_rows_by_id.get(_tid)
                if _existing and bool(_existing.get("metadata_dirty_for_navidrome")):
                    # Corrupted legacy values must not win merely because the
                    # row is dirty: the SQL upsert protects every authority
                    # field on a dirty row, so name the debris fields to force.
                    _malformed = malformed_local_authority_fields(_existing, payload)
                    if _malformed:
                        payload["_force_authority_fields"] = _malformed
                    _conflicts = local_authority_conflicts(_existing, payload)
                    if _conflicts:
                        _dirty_conflicts.append((_tid, _conflicts, payload))
                    else:
                        _confirmed_ids.append(_tid)
                elif _tid:
                    _seen_ids.append(_tid)

                _album_payloads.append(payload)

            for _tid, _fields, _payload in _dirty_conflicts[:5]:
                _row = known_rows_by_id.get(_tid) or {}
                logger.debug(
                    "[NAVIDROME_IMPORT] metadata conflict — local correction preserved",
                    artist=album_artist_value,
                    view_artist=(
                        artist_name
                        if str(artist_name) != str(album_artist_value)
                        else None
                    ),
                    album=album_name,
                    track=_row.get("title") or _tid,
                    fields=",".join(sorted(_fields)),
                    values=" | ".join(
                        f"{field}: local={_row.get(field)!r} "
                        f"remote={_payload.get(field)!r}"
                        for field in sorted(_fields)[:3]
                    )[:500],
                    winner="existing",
                    reason="local correction newer than last verified import",
                )
            _metadata_conflict_count += len(_dirty_conflicts)

            _bulk_ok = False
            if _album_payloads:
                try:
                    with _import_write_guard(
                        "album_upsert", artist=artist_name, album=album_name
                    ) as _lock_ok:
                        if not _lock_ok:
                            raise RuntimeError(
                                "catalogue mutation lock unavailable"
                            )
                        # ⚠️ The return value is CHECKED — see the note in
                        # scan_stage_runner. A refused batch must not pass silently.
                        _bulk_ok = bool(upsert_tracks_bulk(_album_payloads))
                        if not _bulk_ok:
                            logger.warning(
                                "[NAVIDROME_SCAN] Bulk track persist reported FAILURES — "
                                "some rows were refused by the database",
                                artist=artist_name,
                                album=album_name,
                                count=len(_album_payloads),
                            )
                        else:
                            # Only after the transaction committed: rows whose
                            # incoming values agreed with the local correction are
                            # no longer dirty; ordinary rows record the verified
                            # import time. Conflicting dirty rows keep their
                            # authority (and their old navidrome_imported_at).
                            # ONE session for the confirmation/normalisation trio
                            # instead of a fresh connection per helper.
                            with db_session() as _post_session:
                                if _confirmed_ids:
                                    mark_navidrome_import_confirmed(
                                        _confirmed_ids, session=_post_session
                                    )
                                _normalise_va_album_artist(
                                    _album_payloads,
                                    album_artist_value,
                                    session=_post_session,
                                )
                                # ⚠️ THE OTHER DIRECTION. A row left as "Various
                                # Artists" by the old artist-keyed slot is a protected
                                # local-authority value, so the upsert will NOT correct
                                # it — it has to be healed explicitly. Safe because it
                                # only fires when every track artist on the album agrees
                                # with the resolved specific album artist, which a real
                                # compilation can never satisfy.
                                _heal_contaminated_va_album_artist(
                                    _album_payloads,
                                    album_artist_value,
                                    session=_post_session,
                                )
                                _post_session.commit()
                            for _tid in _confirmed_ids:
                                _row = known_rows_by_id.get(_tid)
                                if _row is not None:
                                    _row["metadata_dirty_for_navidrome"] = False
                except DatabaseUnavailable:
                    raise
                except Exception as exc:
                    logger.warning(
                        "[NAVIDROME_SCAN] Bulk track persist failed",
                        artist=artist_name,
                        album=album_name,
                        error=str(exc),
                    )
                if _bulk_ok:
                    # Bookkeeping after the catalogue write lock: these are not
                    # identity mutations and each opens its own DB session. Keeping
                    # them inside stretched the lock by another connection wait.
                    if _seen_ids:
                        try:
                            mark_navidrome_import_seen(_seen_ids)
                        except Exception as exc:
                            logger.debug(
                                "Navidrome import seen stamp skipped",
                                artist=artist_name,
                                album=album_name,
                                error=str(exc),
                            )
                    save_album_state(
                        album=album,
                        album_key=album_name,
                        track_ids=[
                            track.get("id")
                            for track in tracks
                            if track.get("id")
                        ],
                        metadata_fingerprint=_incoming_fingerprint,
                        scan_marker=scan_marker,
                    )

            # ⭐ SAY WHAT WAS ACTUALLY WRITTEN, NOT JUST WHAT WAS ATTEMPTED.
            #
            # Reported: "Navidrome import log is only showing this, but should
            # show what's being imported". The only per-album line fires BEFORE
            # any work is done, so the log announced an import and never
            # confirmed one: an album that stored 0 rows (every track skipped,
            # or the batch refused by the database) looked exactly like a
            # successful import, and the next album announcement was all the
            # operator got.
            #
            # This is still ONE line per album — deliberately not per track,
            # which would flood the log — but it is the half that answers
            # "did it import?".
            _album_label = (
                f"[NAVIDROME_IMPORT] {album_artist_value} - Album "
                f"{album_index}/{len(albums)} '{album_name}'"
            )
            if not _album_payloads:
                log_unified(f"{_album_label}: no importable tracks")
            elif _bulk_ok:
                log_unified(
                    f"{_album_label}: {len(_album_payloads)} track(s) written"
                )
            else:
                _failed_album_names.append(album_name)
                log_unified(
                    f"{_album_label}: {len(_album_payloads)} track(s) NOT written "
                    "(database refused the batch)"
                )

            # ⭐ ONE FOLDER, ONE RELEASE. Mixed MUSICBRAINZ_ALBUMID values inside
            # one album split it in Navidrome (Korn — Untouchables: Canadian
            # release on most tracks, a Japanese bonus edition on one, and one
            # row whose release id was the group UUID). Repair after the batch
            # committed: pick the edition that matches the local tracklist and
            # fan it to every row + file. Two release GROUPS are left alone —
            # that is two same-named albums, not one split album.
            if _bulk_ok:
                try:
                    from services.metadata.album_release_unify_service import (
                        apply_album_release_identity,
                        plan_album_release_identity,
                    )

                    _groups = {
                        str(p.get("musicbrainz_releasegroupid") or "").strip().casefold()
                        for p in _album_payloads
                    }
                    _groups.discard("")
                    _release_ids = {
                        str(p.get("musicbrainz_albumid") or "").strip().casefold()
                        for p in _album_payloads
                    }
                    _release_ids.discard("")
                    if _groups and (
                        len(_release_ids) > 1 or bool(_release_ids & _groups)
                    ):
                        # Provider lookups happen OUTSIDE the mutation lock.
                        _unify_plan = plan_album_release_identity(
                            album_artist_value or artist_name,
                            album_name,
                            release_group_mbid=next(iter(_groups)),
                        )
                        if not _unify_plan.get("skipped"):
                            with _import_write_guard(
                                "release_unify", artist=artist_name, album=album_name
                            ) as _lock_ok:
                                if _lock_ok:
                                    apply_album_release_identity(
                                        _unify_plan,
                                        write_files=True,
                                    )
                except Exception as exc:
                    logger.debug(
                        "[NAVIDROME_SCAN] Release identity unify skipped",
                        artist=artist_name, album=album_name, error=str(exc),
                    )

            if len(album_mbids_seen) > 1:
                logger.warning(
                    "[NAVIDROME_SCAN] Album MBID inconsistency",
                    artist=artist_name,
                    album=album_name,
                    mbid_count=len(album_mbids_seen),
                )

            if diff_mode and album_name not in duplicate_album_names:
                with _import_write_guard(
                    "album_cleanup", artist=artist_name, album=album_name
                ) as _lock_ok:
                    if _lock_ok:
                        with db_session() as _cleanup_session:
                            cleanup_stale_album_tracks_if_needed(
                                artist_name=artist_name,
                                album_name=album_name,
                                cached_ids_for_album=cached_ids_for_album,
                                navidrome_tracks=tracks,
                                live_track_ids=_ambiguous_old_ids or None,
                                allow_cleanup=allow_cleanup,
                                session=_cleanup_session,
                            )
                            _cleanup_session.commit()

        # Explain any album index that had no "Importing album" line. Fast/
        # fingerprint skips are the normal case for an unchanged library, so a
        # per-album line would flood the log; one summary makes the gap visible.
        _unchanged_total = _cached_skip_count + len(_fast_skip_album_ids)
        if _unchanged_total:
            log_unified(
                f"[NAVIDROME_IMPORT] {artist_name}: skipped "
                f"{_unchanged_total} unchanged album(s) "
                "(already imported, no changes)"
            )

        # Deferred cleanup for names that collide once edition markers are
        # stripped.  Runs only when every entry of the name was fetched, so the
        # union genuinely represents everything Navidrome still holds.
        if diff_mode:
            for _dup_name in sorted(duplicate_album_names):
                if duplicate_fetched_counts.get(_dup_name, 0) != duplicate_entry_totals.get(_dup_name, 0):
                    logger.debug(
                        "Skipping colliding-album cleanup - not every entry was fetched",
                        artist=artist_name,
                        album=_dup_name,
                        fetched=duplicate_fetched_counts.get(_dup_name, 0),
                        total=duplicate_entry_totals.get(_dup_name, 0),
                    )
                    continue
                with _import_write_guard(
                    "duplicate_album_cleanup", artist=artist_name, album=_dup_name
                ) as _lock_ok:
                    if _lock_ok:
                        with db_session() as _cleanup_session:
                            cleanup_stale_album_tracks_if_needed(
                                artist_name=artist_name,
                                album_name=_dup_name,
                                cached_ids_for_album=duplicate_cached_ids.get(_dup_name, set()),
                                navidrome_tracks=[
                                    {"id": track_id}
                                    for track_id in duplicate_nav_ids.get(_dup_name, set())
                                ],
                                live_track_ids=_ambiguous_old_ids or None,
                                allow_cleanup=allow_cleanup,
                                session=_cleanup_session,
                            )
                            _cleanup_session.commit()

        # An album_filter that matches nothing used to return silently, so the
        # callers (album pipeline step 1/3) moved on to the popularity scan
        # with no import having happened and no explanation in the log.
        if album_filter and not filter_missing and _albums_matched_filter == 0:
            log_unified(
                f"[NAVIDROME_IMPORT] No album matched the filter '{album_filter}' "
                f"for '{artist_name}' — Navidrome returned {len(albums)} album(s), "
                "none of which matched by name. Nothing was imported."
            )
            logger.warning(
                "[NAVIDROME_IMPORT] Album filter matched no Navidrome album",
                artist=artist_name,
                album_filter=album_filter,
                navidrome_album_count=len(albums),
            )

        # ⚠️ The filter is TOLERANT on purpose (``album_names_match``), so it
        # can match MORE THAN ONE album: asking for "Greatest Hits" matches
        # both "17: Greatest Hits" and "18: Greatest Hits". Every match IS
        # imported, because that is what the request named — but the ambiguity
        # is stated rather than left as a silent surprise, since the user
        # clicked a single album.
        if album_filter and _albums_matched_filter > 1:
            log_unified(
                f"[NAVIDROME_IMPORT] The album filter '{album_filter}' matched "
                f"{_albums_matched_filter} Navidrome albums for '{artist_name}' "
                "— all of them were imported."
            )
            logger.warning(
                "[NAVIDROME_IMPORT] Album filter matched multiple Navidrome albums",
                artist=artist_name,
                album_filter=album_filter,
                matched=_albums_matched_filter,
            )

        if not filter_missing and not album_filter and not diff_mode:
            if navidrome_track_ids:
                with _import_write_guard(
                    "artist_cleanup", artist=artist_name
                ) as _lock_ok:
                    if _lock_ok:
                        with db_session() as _cleanup_session:
                            cleanup_stale_artist_tracks_if_needed(
                                artist_name=artist_name,
                                # Only rows this artist OWNS may be pruned. The prefetch also
                                # loads rows where the artist is merely a guest contributor on
                                # a compilation or collaboration; passing those as "existing"
                                # deleted them whenever the artist's own view lacked them, and
                                # the compilation re-imported them on the next pass.
                                existing_track_ids=existing_owned_track_ids,
                                navidrome_track_ids=navidrome_track_ids | _ambiguous_old_ids,
                                allow_cleanup=allow_cleanup,
                                session=_cleanup_session,
                            )
                            _cleanup_session.commit()
            else:
                log_unified(
                    f"Navidrome Import - {artist_name}: no tracks returned for any "
                    "album — skipping stale-track cleanup (existing local tracks "
                    "preserved). Check Navidrome connectivity."
                )
            with _import_write_guard(
                "empty_artist_dirs_cleanup", artist=artist_name
            ) as _lock_ok:
                if _lock_ok:
                    cleanup_empty_artist_dirs(
                        artist_name=artist_name,
                        canonical_artist_name=canonical_artist_name,
                        allow_cleanup=allow_cleanup,
                    )

        if diff_mode and _album_loop_completed:
            for removed_album in removed_album_names:
                removed_cached_ids = existing_owned_album_tracks.get(
                    removed_album, set()
                )
                if removed_cached_ids:
                    with _import_write_guard(
                        "removed_album_cleanup", artist=artist_name, album=removed_album
                    ) as _lock_ok:
                        if _lock_ok:
                            with db_session() as _cleanup_session:
                                cleanup_stale_album_tracks_if_needed(
                                    artist_name=artist_name,
                                    album_name=removed_album,
                                    cached_ids_for_album=removed_cached_ids,
                                    navidrome_tracks=[],
                                    # A renamed album keeps its track ids under the NEW
                                    # name; they are alive, so they must not be deleted
                                    # just because the old NAME is gone.
                                    live_track_ids=navidrome_track_ids | _ambiguous_old_ids,
                                    allow_cleanup=allow_cleanup,
                                    session=_cleanup_session,
                                )
                                _cleanup_session.commit()

        # ⚠️ THIS IMPORT MAY HAVE JUST REWRITTEN ``tracks.id`` — the id IS the
        # Navidrome song id, so a 0.64 re-encoding or a re-adopted row changes
        # it. The genre / Top-Tracks playlists are built from a CACHED snapshot
        # of those rows (``_GENRE_ROWS_CACHE``, 120s), and nothing else in the
        # import path cleared it: a finalise inside that window pushed the ids
        # the import had just replaced, and the sync reported "stored a
        # different number of tracks than requested" AFTER a clean re-import —
        # the warning telling the operator to re-run the import they had
        # already run.
        try:
            from services.popularity.stages.finalise_stage import (
                invalidate_genre_playlist_rows,
            )

            invalidate_genre_playlist_rows()
        except Exception as _inv_exc:
            logger.debug(
                "Genre playlist row cache invalidation skipped",
                error=str(_inv_exc),
            )

        if _adopted_ids:
            # The cache above is the one that carries Navidrome song ids. The
            # dedicated helper also covers future ID-bearing caches.
            invalidate_track_id_caches()
            try:
                from services.playlists.song_id_reconciliation import (
                    clear_playlist_song_rejections,
                    server_key,
                )

                clear_playlist_song_rejections(server_key(navi_client))
            except Exception as exc:
                logger.debug("Playlist rejection retry reset failed", error=str(exc))
            logger.info(
                "[NAVIDROME_IMPORT] ID adoption invalidated ID-bearing caches",
                artist=artist_name,
            )

        if diff_mode and changed_album_names is not None:
            _result = {
                "changed": True,
                "changed_albums": len(changed_album_names),
                "metadata_conflicts": _metadata_conflict_count,
                "albums_skipped": _cached_skip_count + len(_fast_skip_album_ids),
                "albums_reimported": _albums_reimported,
            }
            if _failed_album_names:
                _result.update({
                    "success": False,
                    "reason": "album_write_failed",
                    "failed_albums": sorted(set(_failed_album_names)),
                })
            return _result

        _result = {
            "changed": True,
            "changed_albums": len(changed_album_names or []),
            "metadata_conflicts": _metadata_conflict_count,
            "albums_skipped": _cached_skip_count + len(_fast_skip_album_ids),
            "albums_reimported": _albums_reimported,
        }
        if _failed_album_names:
            _result.update({
                "success": False,
                "reason": "album_write_failed",
                "failed_albums": sorted(set(_failed_album_names)),
            })
        return _result

    except DatabaseUnavailable:
        logger.debug(
            "scan_artist_to_db paused for database recovery",
            artist=artist_name,
        )
        raise
    except Exception:
        logger.exception("scan_artist_to_db failed", artist=artist_name)
        raise


def pre_import_sync_album_artists(artist_id: str | None = None) -> dict[str, Any]:
    """Compatibility placeholder for album-artist pre-sync."""
    return {
        "success": True,
        "unique_album_artists": 0,
        "new_artists_created": 0,
        "existing_artists": 0,
        "sync_time_ms": 0,
        "new_artists": [],
    }

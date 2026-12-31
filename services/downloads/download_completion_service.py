"""Download completion reconciliation service.

When the Soulseek pipeline requests a download it marks the queue item
``downloading`` and stores the remote ``found_filename``.  This service is
the missing final stage: it watches for the file actually landing on disk and
transfers it into the music library.

Matching precedence (highest first):
1. slskd's completed-transfers API — each entry carries a ``localFilePath``
   that maps the remote filename to the exact on-disk location (no walk).
2. Exact filename match — ``found_filename`` (or its basename) against the
   downloads folder walk.
3. Basename-anywhere match — the queue's ``found_filename`` BASENAME is
   matched against every audio file under the downloads tree (and torrents /
   sibling roots), IGNORING the folder path entirely.  The comparison strips
   accents AND punctuation, so the Aephanemer "Utopie" loop's root cause is
   handled: the peer's remote ``Par‐delà le mur des siècles (instrumental)``
   (U+2010 hyphen + accents + parens) matches the on-disk
   ``par-dela le mur des siecles instrumental`` regardless of which folder or
   peer it came from.
4. Fuzzy match — ``_score_soulseek_candidate`` + metadata verification so
   wrong-version / false-positive files are rejected instead of imported.

After a match is found the file is verified against the queue item's expected
metadata/duration, moved to /music via ``move_track_to_library``, and the row
is promoted to the terminal ``imported`` state (removed from the active queue).

Items whose slskd transfer reached a terminal failed state, or that went stale
while marked ``downloading`` with no file present, are marked failed so the
automatic retry scheduler can re-download them instead of leaving them stuck.

Callers:
    - services/downloads/download_scan_service.check_completed_downloads
      (registered as a queue_orchestrator maintenance hook)
"""

from __future__ import annotations

import json
import os
import re
import unicodedata as _ud
from datetime import datetime, timezone
from typing import Any, Optional

import structlog
from sqlalchemy import text

from db.engine import db_session
from helpers.config_helpers import _SLSKD_MIN_ACCEPT_SCORE, get_length_tolerance_seconds
from helpers.normalization_service import normalize_string, queue_duration_seconds

logger = structlog.get_logger(__name__)

_MUSIC_ROOT = os.environ.get("MUSIC_ROOT", "/music")
_AUDIO_EXTENSIONS = (".mp3", ".flac", ".m4a", ".ogg", ".wav", ".aac", ".wma", ".opus")


def _length_tolerance_seconds() -> float:
    try:
        return float(get_length_tolerance_seconds())
    except Exception:
        return 5.0


def _length_tolerance_for_file(
    file_path: str, queue_item: dict[str, Any]
) -> float:
    """Tolerance for this file: base, plus headroom when filename confirms title.

    The queue metadata matcher grants filename-confirmed files an extra band
    (encoder length metadata routinely differs by 10s). The completion-time
    pre-copy check must use the SAME band, or a file the matcher accepted is
    deleted a moment later for the same 9-11s gap.
    """
    tolerance = _length_tolerance_seconds()
    try:
        from services.downloads.match_engine import filename_evidence
        from services.queue.queue_metadata_matcher import (
            _FILENAME_CONFIRMED_LENGTH_TOLERANCE_SECONDS,
        )

        _matches, title_confirmed = filename_evidence(file_path, queue_item)
        if title_confirmed:
            tolerance += float(_FILENAME_CONFIRMED_LENGTH_TOLERANCE_SECONDS)
    except Exception:
        pass
    return tolerance


def _log_queue_event(event_type: str, message: str, queue_id: int | None) -> None:
    try:
        from services.queue.queue_diagnostics_service import log_queue_event
        log_queue_event(event_type, message, queue_id=queue_id)
    except Exception:
        pass


_STALE_DOWNLOADING_MINUTES = 60
_SLSKD_ACTIVE_STATE_TIMEOUT_MINUTES = 60
_SLSKD_REMOTELY_QUEUED_TIMEOUT_MINUTES = 60
_SLSKD_SUCCEEDED_NOT_FOUND_TIMEOUT_MINUTES = 15
_SLSKD_SUCCEEDED_NOT_FOUND_MAX_CYCLES = 3
_LANDED_NOT_IMPORTED_MAX_CYCLES = 3

#: A pass at or above this is logged at WARNING; anything faster is DEBUG.
#:
#: The stage timings used to be an unconditional INFO line — 3,404 of 12,406 log
#: lines over four days — so a routine maintenance hook buried the events that
#: actually needed attention. The breakdown is unchanged, only its level is
#: conditional on there being something to look at.
_SLOW_PASS_WARNING_MS = 5000.0

#: Total wall-clock budget for one completion pass. A large batch of FLAC
#: conversions/imports can legitimately exceed the 120s maintenance-hook
#: timeout; stopping between items keeps the hook from timing out (and being
#: skipped for the retry cooldown) while leaving the rest for the next pass.
_COMPLETION_PASS_BUDGET_SECONDS = float(
    os.getenv("DOWNLOAD_COMPLETION_PASS_BUDGET_SECONDS", "60")
)

#: How many fuzzy candidates one queue row may read TAGS for.
#:
#: ``_fuzzy_candidates`` returns every file sharing ANY token with the title or
#: artist; on a large downloads tree that is hundreds of files, and each paid a
#: ``read_mp3_metadata`` (a network round-trip when the (path, mtime, size)
#: cache is cold) — one row measured 63 s in ``items_ms``. The filename score
#: is pure string work, so candidates are ranked by it and the tag reads are
#: capped. The exact slskd filename is always evaluated first.
_FUZZY_METADATA_CANDIDATE_LIMIT = int(
    os.getenv("SLSKD_FUZZY_CANDIDATE_LIMIT", "25")
)

#: queue_id -> monotonic time this pass last attempted the row. Rows are
#: attempted least-recently-checked first so a pass that spends its budget on
#: the first couple of rows does not leave the same tail permanently deferred.
_LAST_COMPLETION_CHECKED_AT: dict[int, float] = {}


def _refresh_downloading_item(queue_id: int) -> dict[str, Any] | None:
    try:
        with db_session() as session:
            row = session.execute(
                text("SELECT * FROM download_queue WHERE id = :qid AND status = 'downloading'"),
                {"qid": queue_id},
            ).fetchone()
            return dict(row._mapping) if row else None
    except Exception:
        return None


# =============================================================================
# TRANSFER KEY NORMALISATION & DIRECTORY ROOTS
# =============================================================================

def _normalize_transfer_key(value: str) -> Optional[str]:
    if not value:
        return None
    norm = str(value).replace("\\", "/").strip()
    return norm.lower() or None


def _db_now_naive() -> datetime:
    try:
        with db_session() as session:
            value = session.execute(text("SELECT CURRENT_TIMESTAMP")).scalar()
        if value is not None:
            if isinstance(value, str):
                try:
                    value = datetime.fromisoformat(value)
                except ValueError:
                    return value
            if getattr(value, "tzinfo", None) is not None:
                value = value.replace(tzinfo=None)
            return value
    except Exception:
        pass
    return datetime.utcnow()


def _record_rejected_for_row(
    queue_id: Any,
    username: Any,
    filename: Any,
    reason: str = "",
) -> None:
    """Remember this candidate as rejected FOR THIS QUEUE ROW."""
    if not queue_id or not (username or filename):
        return
    try:
        from db.repositories.queue import record_rejected_candidate

        record_rejected_candidate(
            int(queue_id),
            str(username or ""),
            str(filename or ""),
            reason=reason,
        )
    except Exception as exc:
        logger.debug("Rejected-candidate record failed", queue_id=queue_id, error=str(exc))


def _remember_failed_peer(
    transfer: dict[str, Any],
    queue_id: Any = None,
    reason: str = "",
) -> None:
    """Persist peer block into the DB/pipeline blocklist so it isn't retried."""
    try:
        from services.downloads.download_pipeline_service import _block_peer
        _block_peer(transfer.get("username"), transfer.get("filename"))
    except Exception:
        pass
    if queue_id:
        _record_rejected_for_row(
            queue_id, transfer.get("username"), transfer.get("filename"), reason
        )


def _monitored_downloads_dir() -> str:
    try:
        from services.downloads.download_scan_service import resolve_downloads_dir
        return resolve_downloads_dir()
    except Exception:
        return "?"


def _resolve_walk_roots(downloads_dir: str) -> set[str]:
    """Return the set of valid download/torrent root directories to scan.

    The sibling candidates ("torrents"/"Torrents"/"TORRENTS") are the SAME
    directory on a case-insensitive filesystem. They are deduped by
    ``os.path.normcase`` so the walk is deterministic and the returned path
    keeps the first (canonical, usually lowercase) spelling.
    """
    roots: set[str] = set()
    seen: set[str] = set()

    def _add(path: str | None) -> None:
        if not path:
            return
        try:
            if not os.path.isdir(path):
                return
            key = os.path.normcase(os.path.normpath(path))
        except Exception:
            return
        if key in seen:
            return
        seen.add(key)
        roots.add(path)

    if downloads_dir and downloads_dir != "?":
        _add(downloads_dir)
        try:
            from services.downloads.download_scan_service import resolve_torrents_dir
            _add(resolve_torrents_dir())
        except Exception:
            pass
        _parent = os.path.dirname(os.path.normpath(downloads_dir))
        for _cand in ("torrents", "Torrents", "TORRENTS"):
            _add(os.path.join(_parent, _cand))
    return roots


def _allowed_delete_roots() -> set[str]:
    """Return resolved realpaths of directories where mismatched file deletion is permitted."""
    monitored = _monitored_downloads_dir()
    roots = _resolve_walk_roots(monitored)
    try:
        from services.infrastructure.filesystem_service import resolve_original_archive_dir
        archive_dir = resolve_original_archive_dir()
        if archive_dir and os.path.isdir(archive_dir):
            roots.add(archive_dir)
    except Exception:
        pass
    return {os.path.realpath(r) for r in roots if r and r != "?"}


def _is_safe_to_delete(file_path: str) -> bool:
    """Ensure ``file_path`` is a regular file strictly inside an allowed download root.

    Prevents path traversal attacks (e.g. ``../../etc/passwd``) or accidental
    deletion of library files in ``_MUSIC_ROOT``.
    """
    if not file_path:
        return False
    try:
        real_target = os.path.realpath(file_path)
        if not os.path.isfile(real_target):
            return False

        # Never allow deleting anything inside _MUSIC_ROOT
        if _MUSIC_ROOT:
            real_music = os.path.realpath(_MUSIC_ROOT)
            try:
                if os.path.commonpath([real_target, real_music]) == real_music:
                    return False
            except ValueError:
                pass

        for allowed_root in _allowed_delete_roots():
            try:
                if (
                    os.path.commonpath([real_target, allowed_root]) == allowed_root
                    and real_target != allowed_root
                ):
                    return True
            except ValueError:
                continue
    except Exception:
        return False
    return False


_FILE_ARRIVAL_POLLS = 1
_FILE_ARRIVAL_POLL_SECONDS = 0


def _wait_for_transfer_file(
    found_filename: str,
    local_file_path: str,
    *,
    fs_files: list[dict[str, Any]] | None = None,
    fs_index: dict[str, Any] | None = None,
) -> Optional[str]:
    import time as _time

    monitored = _monitored_downloads_dir()
    candidates = []
    _found = str(found_filename or "").replace("\\", "/").strip()
    base = os.path.basename(_found)

    if monitored and monitored != "?":
        if base:
            candidates.append(os.path.join(monitored, base))
        if _found and not _found.startswith("/"):
            candidates.append(os.path.join(monitored, _found))
    if local_file_path:
        _raw_local = str(local_file_path)
        candidates.append(_raw_local)
        _normalised_local = _raw_local.replace("\\", "/")
        if _normalised_local != _raw_local:
            candidates.append(_normalised_local)

    def _first_existing(paths: list[str]) -> Optional[str]:
        for path in paths:
            try:
                if path and os.path.isfile(path):
                    return path
            except Exception:
                pass
        return None

    # ⚠️ CHECK THE O(1) CANDIDATES FIRST. The old function walked the whole
    # archive root AND every download root before looking at any path — even
    # when slskd's ``localFilePath`` already pointed at an existing file. With
    # several transfers completing per pass those walks ran repeatedly inside
    # the 120 s maintenance budget.
    found = _first_existing(candidates)
    if found:
        return found

    _base_key = ""
    _base_punct = ""
    _base_pfx = ""
    if base:
        def _norm_key(name: str) -> str:
            n = _ud.normalize("NFC", name)
            stripped = _ud.normalize("NFKD", n)
            stripped = "".join(c for c in stripped if not _ud.combining(c))
            return stripped.lower()

        _base_key = _norm_key(base)
        _base_punct = _punctuation_stripped_key(base)
        _base_pfx = _track_prefix_stripped_key(base)

        if fs_index:
            matched_from_index: list[dict[str, Any]] = []
            by_basename = fs_index.get("by_basename") or {}
            for _key in {base.lower(), _base_key, _accent_stripped_key(base)}:
                matched_from_index.extend(by_basename.get(_key, []) or [])
            if _base_punct:
                matched_from_index.extend(
                    (fs_index.get("by_punct") or {}).get(_base_punct, []) or []
                )
            if _base_pfx:
                matched_from_index.extend(
                    (fs_index.get("by_prefix") or {}).get(_base_pfx, []) or []
                )
            for _f in matched_from_index:
                _p = _f.get("full_path") if isinstance(_f, dict) else str(_f)
                if _p:
                    candidates.append(_p)

    try:
        from services.infrastructure.filesystem_service import resolve_original_archive_dir
        _archive_root = resolve_original_archive_dir()
        if _archive_root and os.path.isdir(_archive_root) and base:
            for _aroot, _adirs, _afiles in os.walk(_archive_root):
                if base in _afiles:
                    candidates.append(os.path.join(_aroot, base))
                    break
    except Exception:
        pass

    found = _first_existing(candidates)
    if found:
        return found

    # When the caller already built the per-pass filesystem index, the roots it
    # covers have been searched above. Walking them again per item is what made
    # a 15-item completion pass spend minutes in os.walk.
    if fs_files is None and fs_index is None:
        search_roots = _resolve_walk_roots(monitored)

        if search_roots and base:
            _DEPTH_LIMIT = 8
            for _root_dir in search_roots:
                try:
                    for _root, _dirs, _files in os.walk(_root_dir):
                        _rel_depth = _root.count(os.sep) - _root_dir.count(os.sep)
                        if _rel_depth >= _DEPTH_LIMIT:
                            _dirs[:] = []
                            continue
                        _dirs[:] = [
                            d for d in _dirs
                            if not d.startswith(".") and not d.startswith("__")
                            and d.lower() != "original"
                        ]
                        for _fname in _files:
                            if (
                                _norm_key(_fname) == _base_key
                                or (_base_punct and _punctuation_stripped_key(_fname) == _base_punct)
                                or (_base_pfx and _track_prefix_stripped_key(_fname) == _base_pfx)
                            ):
                                candidates.append(os.path.join(_root, _fname))
                                break
                except Exception:
                    pass

    if not candidates:
        return None

    for _attempt in range(max(1, _FILE_ARRIVAL_POLLS)):
        found = _first_existing(candidates)
        if found:
            return found
        if _FILE_ARRIVAL_POLL_SECONDS > 0 and _attempt < _FILE_ARRIVAL_POLLS - 1:
            _time.sleep(_FILE_ARRIVAL_POLL_SECONDS)
    return None


def _accent_stripped_key(name: str) -> str:
    try:
        nfc = _ud.normalize("NFC", str(name or ""))
        stripped = "".join(c for c in _ud.normalize("NFKD", nfc) if not _ud.combining(c))
        return stripped.lower().strip()
    except Exception:
        return str(name or "").lower().strip()


def _punctuation_stripped_key(name: str) -> str:
    try:
        nfc = _ud.normalize("NFC", str(name or ""))
        stripped = "".join(c for c in _ud.normalize("NFKD", nfc) if not _ud.combining(c))
        return "".join(c for c in stripped.lower() if c.isalnum())
    except Exception:
        return "".join(c for c in str(name or "").lower() if c.isalnum())


_TRACK_NUM_PREFIX_RE = re.compile(r"^\d{1,4}(?:[\s._-]*\d{1,4})*[\s._-]*")


def _basename_without_track_prefix(name: str) -> str:
    try:
        base = str(name or "").strip()
    except Exception:
        return str(name or "")
    return _TRACK_NUM_PREFIX_RE.sub("", base)


def _track_prefix_stripped_key(name: str) -> str:
    try:
        stripped = _basename_without_track_prefix(name)
        nfc = _ud.normalize("NFC", stripped)
        stripped = "".join(c for c in _ud.normalize("NFKD", nfc) if not _ud.combining(c))
        return "".join(c for c in stripped.lower() if c.isalnum())
    except Exception:
        return _punctuation_stripped_key(name)


_SUCCEEDED_NOT_FOUND_CYCLES: dict[int, int] = {}
_LANDED_NOT_IMPORTED_CYCLES: dict[int, int] = {}


def _bump_cycle_counter(counter: dict[int, int], queue_id: int) -> int:
    counter[int(queue_id)] = counter.get(int(queue_id), 0) + 1
    return counter[int(queue_id)]


def _clear_cycle_counter(counter: dict[int, int], queue_id: int) -> None:
    counter.pop(int(queue_id), None)


def _is_stale_queue_item(
    item: dict[str, Any],
    stale_minutes: int = 10,
    now: datetime | None = None,
) -> bool:
    updated_at = item.get("updated_at")
    if not updated_at:
        return False
    try:
        updated_text = str(updated_at).replace("Z", "+00:00")
        updated_dt = datetime.fromisoformat(updated_text)
        if updated_dt.tzinfo is not None:
            updated_dt = updated_dt.astimezone(timezone.utc).replace(tzinfo=None)
        if now is None:
            now = _db_now_naive()
        return (now - updated_dt).total_seconds() >= (stale_minutes * 60)
    except Exception:
        return False


# =============================================================================
# FILE MATCHING & INDEXING
# =============================================================================

def _build_download_index(fs_files: list[dict[str, Any]]) -> dict[str, Any]:
    by_rel_norm: dict[str, dict[str, Any]] = {}
    by_basename: dict[str, list[dict[str, Any]]] = {}
    by_punct: dict[str, list[dict[str, Any]]] = {}
    by_prefix: dict[str, list[dict[str, Any]]] = {}
    by_token: dict[str, list[dict[str, Any]]] = {}

    try:
        from services.queue.queue_scoring import _tokenize_meaningful
    except Exception:
        _tokenize_meaningful = None

    for f in fs_files:
        rel = f["rel_path"].replace("\\", "/")
        norm = _normalize_transfer_key(rel)
        if norm:
            by_rel_norm.setdefault(norm, f)
        base = os.path.basename(rel)
        by_basename.setdefault(base.lower(), []).append(f)
        _stripped = _accent_stripped_key(base)
        if _stripped and _stripped != base.lower():
            by_basename.setdefault(_stripped, []).append(f)
        _punct = _punctuation_stripped_key(base)
        if _punct:
            by_punct.setdefault(_punct, []).append(f)
        _pfx = _track_prefix_stripped_key(base)
        if _pfx:
            by_prefix.setdefault(_pfx, []).append(f)
        if _tokenize_meaningful is not None:
            for token in set(_tokenize_meaningful(base)):
                by_token.setdefault(token, []).append(f)

    return {
        "by_rel_norm": by_rel_norm,
        "by_basename": by_basename,
        "by_punct": by_punct,
        "by_prefix": by_prefix,
        "by_token": by_token,
    }


def _fuzzy_candidates(
    fs_index: dict[str, Any],
    item: dict[str, Any],
    fs_files: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    try:
        from helpers.normalization_service import normalize_artist
        from services.queue.queue_scoring import (
            _tokenize_meaningful,
            normalize_core_title,
        )
    except Exception:
        return []

    tokens: set[str] = set(_tokenize_meaningful(normalize_core_title(item.get("title") or "")))
    artist_names = [item.get("artist") or ""]
    try:
        from services.metadata.artist_alias_service import get_artist_match_names

        artist_names = get_artist_match_names(
            item.get("artist") or "",
            include_musicbrainz=True,
            allow_network=True,
            require_known_mbid=True,
        ) or artist_names
    except Exception:
        pass
    for _artist_name in artist_names:
        tokens |= set(_tokenize_meaningful(normalize_artist(_artist_name or "") or ""))

    if not tokens:
        return []

    token_index = fs_index.get("by_token") or {}
    seen: dict[str, dict[str, Any]] = {}
    for token in tokens:
        for f in token_index.get(token, []):
            seen.setdefault(f["full_path"], f)

    punct_index = fs_index.get("by_punct") or {}
    title_key = _punctuation_stripped_key(normalize_core_title(item.get("title") or ""))
    if title_key:
        for f in punct_index.get(title_key, []):
            seen.setdefault(f["full_path"], f)

    return list(seen.values()) if seen else []


def _file_matches_queue_item(
    file_path: str,
    queue_item: dict[str, Any],
    relative_name: str | None = None,
    detail: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    try:
        from helpers.config_helpers import get_search_quality_config
        _allowed = set(get_search_quality_config().get("allowed_formats") or set())
    except Exception:
        _allowed = set()
    if _allowed:
        _ext = os.path.splitext(str(file_path or ""))[1].lower().lstrip(".")
        if _ext not in _allowed:
            if detail is not None:
                detail.clear()
                detail["reason"] = "unsupported_format"
                detail["found_format"] = _ext
                detail["allowed_formats"] = sorted(_allowed)
            return False, "unsupported_format"

    meta_state = None
    try:
        from services.queue.queue_metadata_matcher import _metadata_matches_queue_item
        meta_state = _metadata_matches_queue_item(file_path, queue_item, detail=detail)
    except Exception as exc:
        logger.debug("Metadata check failed", file_path=file_path, error=str(exc))

    if meta_state is True:
        return True, "metadata"
    if meta_state is False:
        return False, "metadata"

    if detail is not None:
        detail.clear()

    try:
        from services.downloads.match_engine import filename_matches_queue_item
        is_match = filename_matches_queue_item(file_path, queue_item)
    except Exception as exc:
        logger.debug("Filename match failed", file_path=file_path, error=str(exc))
        is_match = False
    if not is_match and detail is not None:
        detail["reason"] = "filename_mismatch"
    return bool(is_match), "filename"


def _matching_file_exists_unconfirmed(
    item: dict[str, Any],
    fs_files: list[dict[str, Any]],
    downloads_dir: str,
) -> Optional[str]:
    try:
        from helpers.normalization_service import normalize_core_filename
        from services.queue.queue_scoring import (
            _tokenize_meaningful,
            normalize_core_title,
        )
    except Exception:
        return None

    item_title = normalize_core_title(item.get("title") or "")
    if not item_title:
        return None

    title_tokens = set(_tokenize_meaningful(item_title))
    if not title_tokens:
        return None

    for f in (fs_files or []):
        rel = str(f.get("rel_path") or "").replace("\\", "/")
        base = normalize_core_filename(os.path.basename(rel))
        base_tokens = set(_tokenize_meaningful(base))
        if title_tokens.issubset(base_tokens):
            return rel
    return None


def _file_artist_matches_queue_item(file_path: str, queue_item: dict[str, Any]) -> Optional[bool]:
    try:
        from helpers.config_helpers import _GENERIC_COMPILATION_ARTISTS
        from helpers.metadata_reader import read_mp3_metadata
        from helpers.normalization_service import normalize_artist, split_artist_credit
    except Exception:
        return None

    try:
        meta = read_mp3_metadata(file_path) or {}
    except Exception:
        return None

    file_artist = str(meta.get("artist") or "").strip()
    file_album_artist = str(meta.get("album_artist") or "").strip()

    def _artist_keys(*values: str) -> list[str]:
        keys: list[str] = []
        try:
            from services.metadata.artist_alias_service import get_artist_match_names
        except Exception:
            get_artist_match_names = None  # type: ignore[assignment]
        for value in values:
            raw = str(value or "").strip()
            if not raw:
                continue
            names = [raw]
            if get_artist_match_names is not None:
                try:
                    names = get_artist_match_names(
                        raw,
                        include_musicbrainz=True,
                        allow_network=True,
                        require_known_mbid=True,
                    ) or [raw]
                except Exception:
                    names = [raw]
            for name in names:
                for candidate in [name, *split_artist_credit(name)]:
                    key = normalize_artist(candidate)
                    if key and key not in keys:
                        keys.append(key)
        return keys

    file_artists = _artist_keys(file_artist, file_album_artist)
    if not file_artists:
        return None
    if file_artists and all(a in _GENERIC_COMPILATION_ARTISTS for a in file_artists):
        return None

    queue_artists = _artist_keys(
        str(queue_item.get("artist") or "").strip(),
        str(queue_item.get("album_artist") or "").strip(),
    )
    if not queue_artists:
        return None

    if all(qa in _GENERIC_COMPILATION_ARTISTS for qa in queue_artists):
        return None

    for fa in file_artists:
        for qa in queue_artists:
            if fa == qa or (fa and qa and (fa in qa or qa in fa)):
                return True

    return False


def _claim_file(file_path: str, claimed_files: set[str], downloads_dir: str) -> None:
    try:
        rel = (
            os.path.relpath(file_path, downloads_dir)
            if downloads_dir and os.path.isabs(file_path)
            else file_path
        )
        norm = _normalize_transfer_key(rel)
        if norm:
            claimed_files.add(norm)
            claimed_files.add(os.path.basename(norm))
    except Exception:
        pass


def _is_file_claimed(file_path: str, claimed_files: set[str], downloads_dir: str) -> bool:
    if not claimed_files:
        return False
    try:
        rel = (
            os.path.relpath(file_path, downloads_dir)
            if downloads_dir and os.path.isabs(file_path)
            else file_path
        )
        norm = _normalize_transfer_key(rel)
        return bool(norm and (norm in claimed_files or os.path.basename(norm) in claimed_files))
    except Exception:
        return False


def _queue_row_references_file(local_path: str, downloads_dir: str) -> bool:
    try:
        variants: set[str] = set()
        for p in (local_path, os.path.normpath(local_path), os.path.realpath(local_path)):
            variants.add(str(p))
            variants.add(str(p).replace("\\", "/"))
            norm = _normalize_transfer_key(str(p))
            if norm:
                variants.add(norm)

        base = os.path.basename(str(local_path))
        if downloads_dir:
            try:
                rel = os.path.relpath(str(local_path), downloads_dir)
                variants.add(rel)
                variants.add(rel.replace("\\", "/"))
                rel_norm = _normalize_transfer_key(rel)
                if rel_norm:
                    variants.add(rel_norm)
            except Exception:
                pass

        variants = {v for v in variants if v}
        if not variants:
            return False

        with db_session() as session:
            for v in variants:
                if session.execute(
                    text("SELECT 1 FROM download_queue WHERE file_path = :v OR found_filename = :v LIMIT 1"),
                    {"v": v},
                ).fetchone():
                    return True
            if session.execute(
                text("SELECT 1 FROM download_queue WHERE LOWER(found_filename) = :b OR LOWER(file_path) = :b LIMIT 1"),
                {"b": base.lower()},
            ).fetchone():
                return True
    except Exception:
        return True
    return False


def _music_delete_roots() -> list[str]:
    roots: list[str] = []
    try:
        from services.infrastructure.filesystem_service import resolve_music_dir

        configured = resolve_music_dir()
        if configured:
            roots.append(str(configured))
    except Exception:
        pass
    for key in ("MUSIC_FOLDER", "MUSIC_ROOT", "MUSIC_DIR"):
        value = os.environ.get(key)
        if value:
            roots.append(str(value))
    roots.append("/music")
    return [root for root in roots if root]


def _is_safe_music_delete(path: str) -> bool:
    """True when *path* is inside a configured music library root."""
    try:
        real = os.path.realpath(path)
    except Exception:
        return False
    for root in _music_delete_roots():
        try:
            root_real = os.path.realpath(root)
        except Exception:
            continue
        if real == root_real or real.startswith(root_real + os.sep):
            return True
    return False


def _replaced_track_file_path(item: dict[str, Any]) -> str | None:
    """The library file of the track this queue row replaces (if any)."""
    old_id = str(item.get("replace_track_id") or "").strip()
    if not old_id:
        return None
    try:
        from sqlalchemy import text

        from db.engine import db_session

        with db_session() as session:
            row = session.execute(
                text(
                    "SELECT file_path FROM tracks "
                    "WHERE CAST(id AS TEXT) = :id"
                ),
                {"id": old_id},
            ).first()
        raw = str(row[0] or "").strip() if row and row[0] else ""
    except Exception:
        return None
    if not raw:
        return None
    try:
        from services.metadata.tag_file_service import resolve_music_file_path

        return resolve_music_file_path(raw) or raw
    except Exception:
        return raw


def _delete_replaced_track(
    item: dict[str, Any],
    new_path: str,
    *,
    replace_path: str | None = None,
) -> None:
    """Delete the library track a redownload was queued to replace.

    Called ONLY after the new file has verified and the queue row is marked
    imported. ``replace_path`` is the OLD path captured BEFORE the import, not
    read after it: ``_apply_stored_metadata`` can adopt the old row by recording
    MBID and move its ``file_path`` to the new file, which would otherwise make
    this cleanup miss the orphaned old file.

    It is deliberately conservative:

    * no ``replace_track_id`` → ordinary download, nothing to do;
    * the captured old path equals the new path → replaced in place;
    * the old path is outside every configured music root → refuse;
    * the tracks row is kept when the import reused it (its current
      ``file_path`` is the new file), and removed otherwise.
    """
    old_id = str(item.get("replace_track_id") or "").strip()
    if not old_id:
        return
    replace_path = str(replace_path or "").strip()

    try:
        from sqlalchemy import text

        from db.engine import db_session
    except Exception:
        return

    try:
        with db_session() as session:
            row = session.execute(
                text(
                    "SELECT id, file_path, title, artist, album FROM tracks "
                    "WHERE CAST(id AS TEXT) = :id"
                ),
                {"id": old_id},
            ).mappings().first()
    except Exception as exc:
        logger.warning(
            "Replaced-track lookup failed",
            queue_id=item.get("id"), replace_track_id=old_id, error=str(exc),
        )
        return

    if row is None:
        logger.debug(
            "Replaced track no longer exists", queue_id=item.get("id"),
            replace_track_id=old_id,
        )
        # The row is gone but the captured old file may still be on disk.
        if not replace_path:
            return
        old_path = replace_path
        row = {}
    else:
        old_path = replace_path or str(row.get("file_path") or "").strip()

    current_path = str(row.get("file_path") or "").strip() if row else ""
    try:
        new_real = os.path.realpath(new_path) if new_path else ""
        old_real = os.path.realpath(old_path) if old_path else ""
        current_real = os.path.realpath(current_path) if current_path else ""
    except Exception:
        new_real = old_real = current_real = ""
    if old_path and new_real and old_real == new_real:
        logger.debug(
            "Replaced track reused the imported path — keeping it",
            queue_id=item.get("id"), replace_track_id=old_id, path=old_path,
        )
        return

    if old_path and os.path.isfile(old_path):
        if not _is_safe_music_delete(old_path):
            logger.warning(
                "Refused to delete replaced track outside music roots",
                queue_id=item.get("id"), replace_track_id=old_id, path=old_path,
            )
            return
        try:
            os.remove(old_path)
            logger.info(
                "Deleted replaced track file",
                queue_id=item.get("id"),
                replace_track_id=old_id,
                path=old_path,
                title=row.get("title"),
                artist=row.get("artist"),
            )
        except Exception as exc:
            logger.warning(
                "Could not delete replaced track file",
                queue_id=item.get("id"), replace_track_id=old_id,
                path=old_path, error=str(exc),
            )
            return

    # The old file is gone (or was already missing). Drop the stale row ONLY
    # if the import did not reuse it. ``_apply_stored_metadata`` resolves the
    # row by recording MBID and can update its file_path to the NEW file; that
    # row is the live track now, so deleting it would delete the replacement.
    if current_path and new_real and current_real == new_real:
        logger.debug(
            "Replaced track row was reused by the import — keeping the row",
            queue_id=item.get("id"), replace_track_id=old_id, path=current_path,
        )
        return
    try:
        from db.repositories.tracks import delete_tracks_by_id

        delete_tracks_by_id(
            {old_id}, context="replaced by a better download version"
        )
    except Exception as exc:
        logger.warning(
            "Could not delete replaced track row",
            queue_id=item.get("id"), replace_track_id=old_id, error=str(exc),
        )


def _delete_mismatched_download(file_path: str, queue_id: int, reason: str) -> None:
    """Safely delete a mismatched file only if it resides within allowed download roots."""
    try:
        if not _is_safe_to_delete(file_path):
            logger.warning(
                "Refused to delete file outside allowed download roots",
                queue_id=queue_id,
                path=file_path,
                reason=reason,
            )
            return
        os.remove(os.path.realpath(file_path))
        logger.warning("Deleted mismatched download", queue_id=queue_id, path=file_path, reason=reason)
    except Exception as exc:
        logger.warning("Could not delete mismatched file", queue_id=queue_id, path=file_path, error=str(exc))


def _queue_reject_failure_reason(match_source: str) -> str:
    if match_source == "unsupported_format":
        return "Downloaded file type is not an allowed format; deleted and rescheduled"
    return "Downloaded file did not match queue item; deleted and rescheduled"


DISCARD_REASON_LABELS: dict[str, str] = {
    "wrong_artist": "Wrong artist",
    "wrong_length": "Wrong length",
    "title_mismatch": "Different song",
    "edition_mismatch": "Different edition",
    "requested_variant_missing": "Requested version missing",
    "featured_artist_missing": "Featured artist missing",
    "filename_mismatch": "Filename does not match",
    "unsupported_format": "File type not allowed",
}


def _discard_reason(detail: dict[str, Any], match_source: str) -> str:
    reason = str((detail or {}).get("reason") or "").strip()
    if reason:
        return reason
    return "unsupported_format" if match_source == "unsupported_format" else "filename_mismatch"


def _discard_detail_sentence(detail: dict[str, Any], match_source: str) -> str:
    reason = _discard_reason(detail, match_source)
    found_artist = str(detail.get("found_artist") or "").strip()
    found_len = detail.get("found_length_seconds")
    want_len = detail.get("expected_length_seconds")

    def _mmss(seconds: Any) -> str:
        try:
            total = int(round(float(seconds)))
        except (TypeError, ValueError):
            return ""
        return f"{total // 60}:{total % 60:02d}"

    if reason == "wrong_artist":
        if found_artist:
            return f"Wrong artist — the file is credited to '{found_artist}'"
        return "Wrong artist — the file has no usable artist tag"

    if reason == "wrong_length":
        got, want = _mmss(found_len), _mmss(want_len)
        # ⚠️ STATE THE DIFFERENCE, NOT JUST THE TWO LENGTHS.
        #
        # Reported from the discard list: "Wrong length — the file is 4:03 but
        # the queue item is 3:58". 3:58 vs 4:03 is a 5s difference, which is
        # exactly the default tolerance — so the sentence read as a bug report
        # when it was really a boundary case. Rounding to m:ss also HIDES the
        # size of the gap (4:02.6 vs 3:58.4 renders as "4:03" and "3:58" but is
        # 4.2s). Showing the delta and the tolerance makes the verdict auditable.
        tolerance = detail.get("length_tolerance_seconds")
        delta = detail.get("length_difference_seconds")
        try:
            delta_value = float(delta) if delta is not None else None
        except (TypeError, ValueError):
            delta_value = None
        if delta_value is None and found_len and want_len:
            try:
                delta_value = abs(float(found_len) - float(want_len))
            except (TypeError, ValueError):
                delta_value = None

        if got and want:
            sentence = f"Wrong length — the file is {got} but the queue item is {want}"
            if delta_value is not None:
                try:
                    tolerance_value = float(tolerance) if tolerance is not None else None
                except (TypeError, ValueError):
                    tolerance_value = None
                # One decimal: a 4.2s gap rounded to "4s" would look within a 5s
                # tolerance and read as a contradiction.
                sentence += f" ({delta_value:.1f}s apart"
                if tolerance_value is not None:
                    sentence += f", tolerance {tolerance_value:g}s"
                sentence += ")"
            return sentence
        if got:
            return f"Wrong length — the file is {got}"
        return "Wrong length — did not match the queue item"

    if reason == "title_mismatch":
        found_title = str(detail.get("found_title") or "").strip()
        if found_title:
            return f"Different song — the file is titled '{found_title}'"
        return "Different song — the file's title does not match"

    if reason == "edition_mismatch":
        # ⚠️ NAME THE ANNOTATIONS. "the file's edition annotation does not match"
        # tells the user nothing they can act on — and cannot be told apart from
        # a false positive. Reported cases ("Mama" vs a plain "Mama" title, and
        # "Architecture of Aggression") turned out to be ordinary titles whose
        # edition check disagreed for reasons the message never showed.
        file_ann = str(detail.get("file_edition_annotation") or "").strip()
        queue_ann = str(detail.get("queue_edition_annotation") or "").strip()
        if file_ann and queue_ann:
            return (
                f"Different edition — the file is '{file_ann}' "
                f"but the queue item is '{queue_ann}'"
            )
        if file_ann:
            return f"Different edition — the file is '{file_ann}' but the queue item has none"
        if queue_ann:
            return f"Different edition — the queue item is '{queue_ann}' but the file has none"
        return "Different edition — the file's edition annotation does not match"

    if reason == "unsupported_format":
        ext = str(detail.get("found_format") or "").lstrip(".")
        allowed = ", ".join(detail.get("allowed_formats") or [])
        if ext:
            return f"File type not allowed — '.{ext}'" + (f" (allowed: {allowed})" if allowed else "")
        return "File type not allowed"

    if reason == "filename_mismatch":
        return "Filename does not match the queue item"

    return "Downloaded file did not match queue item"


def _record_discarded_download(
    *,
    item: dict[str, Any],
    queue_id: int | None,
    detail: dict[str, Any] | None,
    match_source: str,
    filename: str = "",
) -> None:
    try:
        from db.repositories.queue_rejections import record_rejection

        _detail = dict(detail or {})
        reason = _discard_reason(_detail, match_source)
        sentence = _discard_detail_sentence(_detail, match_source)

        record_rejection(
            reason=reason,
            queue_id=queue_id,
            artist=str(item.get("artist") or ""),
            title=str(item.get("title") or ""),
            album=str(item.get("album") or ""),
            detail=sentence,
            found_artist=str(_detail.get("found_artist") or ""),
            found_title=str(_detail.get("found_title") or ""),
            found_length_seconds=_detail.get("found_length_seconds"),
            expected_length_seconds=_detail.get("expected_length_seconds"),
            filename=filename,
        )
    except Exception as exc:
        logger.debug("Could not record discarded download", queue_id=queue_id, error=str(exc))


def _block_peer_for_queue_item(
    queue_id: int,
    found_filename: str | None = None,
    reason: str = "rejected download",
) -> None:
    """Block the peer that served a rejected file, and record the candidate on the row."""
    _remote = str(found_filename or "").replace("\\", "/").strip()
    _blocked_user = ""
    try:
        from api_clients.slskd_http import get_slskd_client
        from services.downloads.slskd_service import SlskdService

        client = get_slskd_client()
        if client is not None:
            slskd = SlskdService(http_client=client)

            _remote_norm = _normalize_transfer_key(_remote) if _remote else None
            _remote_base = os.path.basename(_remote_norm or "") if _remote_norm else None

            for transfer in slskd.get_completed_transfers():
                username = str(transfer.get("username") or "")
                remote = str(transfer.get("filename") or "").replace("\\", "/").strip()
                remote_norm = _normalize_transfer_key(remote) if remote else None
                remote_base = os.path.basename(remote_norm or "") if remote_norm else None
                if not username:
                    continue
                matches = (
                    (_remote_norm and remote_norm == _remote_norm)
                    or (_remote_base and remote_base == _remote_base)
                    or (_remote_base and remote_norm and remote_norm.endswith(f"/{_remote_base}"))
                )
                if not matches:
                    continue
                _blocked_user = username
                if remote:
                    _remote = remote
                try:
                    from services.downloads.download_pipeline_service import _block_peer
                    _block_peer(username, remote)
                    logger.warning(
                        "Blocked peer/file combination after mismatched download",
                        scope="peer_track_cooldown",
                        queue_id=queue_id,
                        username=username,
                        filename=remote[:120],
                    )
                except Exception as _be:
                    logger.debug("Peer block skipped", queue_id=queue_id, error=str(_be))
                break
    except Exception as exc:
        logger.debug("Peer-block lookup failed", queue_id=queue_id, error=str(exc))

    _record_rejected_for_row(queue_id, _blocked_user, _remote, reason)


def _extract_duration_seconds(file_path: str) -> Optional[int]:
    try:
        from helpers.metadata_reader import read_mp3_metadata
        meta = read_mp3_metadata(file_path) or {}
        dur = meta.get("duration_ms")
        if not dur:
            return None
        seconds = queue_duration_seconds(dur)
        return int(seconds) if seconds else None
    except Exception:
        return None


# =============================================================================
# MOVE / IMPORT
# =============================================================================

_ALBUM_LEVEL_COLUMNS: tuple[str, ...] = (
    "musicbrainz_albumtype",
    "musicbrainz_albumstatus",
    "musicbrainz_albumartistid",
    "musicbrainz_releasegroupid",
    "releasecountry",
    "originalyear",
    "originaldate",
    "releasedate",
    "release_title",
    "release_year",
    "disctotal",
    "recordlabel",
    "catalognumber",
    "barcode",
    "media",
)

_ALBUM_FIELD_SOURCES: tuple[str, ...] = ("stored", "sibling", "MusicBrainz", "missing")
_SOURCE_MAP_LOGGED_KEY = "_album_source_map_logged"


def _album_level_mb_fields(release: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    mapping = {
        "musicbrainz_albumtype": release.get("album_type"),
        "musicbrainz_albumstatus": release.get("status"),
        "musicbrainz_albumartistid": release.get("album_artist_mbid"),
        "musicbrainz_releasegroupid": release.get("release_group_mbid"),
        "releasecountry": release.get("releasecountry"),
        "originalyear": release.get("original_year"),
        "originaldate": release.get("original_date"),
        "releasedate": release.get("releasedate"),
        "release_title": (
            release.get("specific_release_title")
            or release.get("release_title")
        ),
        "release_year": (
            release.get("version_release_year")
            if release.get("version_release_year") not in (None, "")
            else release.get("release_year")
        ),
        "disctotal": release.get("disctotal"),
        "recordlabel": release.get("recordlabel"),
        "catalognumber": release.get("catalognumber"),
        "barcode": release.get("barcode"),
        "media": release.get("media"),
    }
    for column, value in mapping.items():
        if value is not None and str(value).strip() != "":
            out[column] = value

    _genres = _album_level_genres(release)
    if _genres:
        out["musicbrainz_album_genres"] = _genres
    return out


def _album_level_genres(release: dict[str, Any]) -> str:
    from services.enrichment.genre_aggregation_service import (
        strip_track_affiliation_tags,
    )

    names: list[str] = []
    seen: set[str] = set()
    for raw in (
        release.get("release_group_genres"),
        release.get("release_genres"),
    ):
        for genre in strip_track_affiliation_tags(raw):
            key = genre.casefold()
            if key and key not in seen:
                seen.add(key)
                names.append(genre)
    return ", ".join(names)


def _describe_album_source_map(sources: dict[str, str]) -> str:
    return " ".join(
        f"{name}=[{' '.join(c for c in _ALBUM_LEVEL_COLUMNS if sources.get(c) == name) or '-'}]"
        for name in _ALBUM_FIELD_SOURCES
    )


def _resolve_album_level_metadata(item: dict[str, Any]) -> dict[str, Any]:
    resolved: dict[str, Any] = {}
    sources: dict[str, str] = {c: "missing" for c in _ALBUM_LEVEL_COLUMNS}

    for column in _ALBUM_LEVEL_COLUMNS:
        value = item.get(column)
        if value is not None and str(value).strip() != "":
            resolved[column] = value
            sources[column] = "stored"

    stored = item.get("metadata")
    if isinstance(stored, str):
        try:
            stored = json.loads(stored or "{}") or {}
        except Exception:
            stored = {}
    if isinstance(stored, dict):
        album_payload = stored.get("album_metadata")
        if isinstance(album_payload, dict):
            for column, value in album_payload.items():
                if (
                    column not in resolved
                    and value is not None
                    and str(value).strip() != ""
                ):
                    resolved[column] = value
                    if column in sources:
                        sources[column] = "stored"

    _inherit_release = str(
        item.get("release_mbid") or item.get("release_id") or ""
    ).strip()
    _inherit_group = str(item.get("musicbrainz_releasegroupid") or "").strip()
    _missing_album_cols = [c for c in _ALBUM_LEVEL_COLUMNS if not resolved.get(c)]
    if _missing_album_cols:
        try:
            with db_session() as session:
                sibling = session.execute(
                    text(
                        f"""
                        SELECT {', '.join(_ALBUM_LEVEL_COLUMNS)}
                        FROM tracks
                        WHERE LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = LOWER(:artist)
                          AND LOWER(COALESCE(album, '')) = LOWER(:album)
                          AND COALESCE(file_path, '') NOT LIKE '__queued_for_download__%%'
                          AND (
                                (:inherit_release = '' AND :inherit_group = '')
                             OR LOWER(COALESCE(musicbrainz_album_mbid, '')) = LOWER(:inherit_release)
                             OR (
                                    :inherit_group <> ''
                                AND LOWER(COALESCE(musicbrainz_releasegroupid, '')) = LOWER(:inherit_group)
                                )
                          )
                        ORDER BY CASE
                            WHEN :inherit_release <> ''
                             AND LOWER(COALESCE(musicbrainz_album_mbid, '')) = LOWER(:inherit_release)
                                THEN 0
                            WHEN COALESCE(musicbrainz_releasegroupid, '') <> '' THEN 1
                            ELSE 2
                        END, id
                        LIMIT 1
                        """
                    ),
                    {
                        "artist": item.get("album_artist") or item.get("artist"),
                        "album": item.get("album"),
                        "inherit_release": _inherit_release,
                        "inherit_group": _inherit_group,
                    },
                ).fetchone()
            if sibling is not None:
                mapping = getattr(sibling, "_mapping", None) or dict(sibling)
                for column in _ALBUM_LEVEL_COLUMNS:
                    if column in resolved:
                        continue
                    value = mapping.get(column)
                    if value is not None and str(value).strip() != "":
                        resolved[column] = value
                        sources[column] = "sibling"
        except Exception as exc:
            logger.debug(
                "Album MBID inheritance from library rows failed",
                album=item.get("album"), error=str(exc),
            )

    release_mbid = str(
        item.get("release_mbid") or item.get("release_id") or ""
    ).strip()

    # ⭐⭐ THE ALBUM'S OWN RELEASE WINS OVER THE ONE THE TRACK WAS QUEUED FROM.
    #
    # Reported: "when I select to download missing tracks, they import as a
    # different album on navidrome rather than matching the album that it was
    # selected to download from".
    #
    # Navidrome groups an album by album NAME + album artist + the MusicBrainz
    # RELEASE id in the file's tags. A queued missing track carries the release
    # id of the release the MISSING LIST was computed against, which is not
    # always the release the album's existing tracks store — a same-named
    # edition (different country, disc count or barcode) resolves to a different
    # MBID. Writing that id onto the new file gives Navidrome two albums with the
    # same name, which is exactly the reported symptom.
    #
    # The sibling rows of THIS album are authoritative: they are what Navidrome
    # already groups together, so the new file must adopt their release id
    # instead of introducing a second one. Only when the album has no existing
    # rows (a brand-new album) does the queued release id stand.
    _album_release_mbid = ""
    _album_year = ""
    try:
        with db_session() as session:
            _row = session.execute(
                text(
                    """
                    SELECT musicbrainz_album_mbid, file_path,
                           release_year, year
                    FROM tracks
                    WHERE LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = LOWER(:artist)
                      AND LOWER(COALESCE(album, '')) = LOWER(:album)
                      AND musicbrainz_album_mbid IS NOT NULL
                      AND TRIM(musicbrainz_album_mbid) <> ''
                      AND COALESCE(file_path, '') NOT LIKE '__queued_for_download__%%'
                      -- ⚠️ SCOPED EXACTLY LIKE THE INHERITANCE QUERY ABOVE.
                      --
                      -- "The album's own release wins" must not mean "ANY
                      -- same-NAMED album in the library wins": a remaster or a
                      -- different edition is the same name, a different release
                      -- group. Adopting its id split the album in Navidrome in
                      -- the opposite direction (the queued release was replaced
                      -- by an unrelated one). Only a row that IS the queued
                      -- release, or shares its release group, may donate. A row
                      -- naming no release keeps the name-only behaviour.
                      --
                      -- ⚠️ BOTH IDENTIFIERS ARE MATCHED AGAINST BOTH COLUMNS.
                      --
                      -- Reported: a downloaded file carried the RELEASE-GROUP
                      -- UUID in musicbrainz_albumid and no separate group. The
                      -- queued id therefore matched neither this row's release
                      -- id (correct) nor its group (only compared group-to-
                      -- group), so adoption was refused and Navidrome kept the
                      -- file as a second release. A UUID is the same identifier
                      -- wherever it is written, so the queued release or group
                      -- is now accepted on either side.
                      AND (
                            (:adopt_release = '' AND :adopt_group = '')
                         OR (:adopt_release <> '' AND (
                                LOWER(COALESCE(musicbrainz_album_mbid, '')) = LOWER(:adopt_release)
                             OR LOWER(COALESCE(musicbrainz_releasegroupid, '')) = LOWER(:adopt_release)
                            ))
                         OR (:adopt_group <> '' AND (
                                LOWER(COALESCE(musicbrainz_album_mbid, '')) = LOWER(:adopt_group)
                             OR LOWER(COALESCE(musicbrainz_releasegroupid, '')) = LOWER(:adopt_group)
                            ))
                         -- ⭐ THE ORIGINAL MISSING-TRACK CASE.
                         --
                         -- A library row that carries NO release group gives no
                         -- edition evidence, so the name+album-artist match is
                         -- the best available and the row may donate its release
                         -- (this is what stops a missing track splitting the
                         -- album). A row that DOES carry a group is only adopted
                         -- when the queued release/group corroborates it; that is
                         -- what refuses a remaster or an unrelated edition.
                         OR (
                                COALESCE(musicbrainz_releasegroupid, '') = ''
                            AND COALESCE(musicbrainz_album_mbid, '') <> ''
                         )
                      )
                    ORDER BY CASE
                        WHEN :adopt_release <> ''
                         AND LOWER(COALESCE(musicbrainz_album_mbid, '')) = LOWER(:adopt_release)
                            THEN 0
                        WHEN :adopt_group <> ''
                         AND LOWER(COALESCE(musicbrainz_releasegroupid, '')) = LOWER(:adopt_group)
                            THEN 1
                        ELSE 2
                    END, id
                    LIMIT 1
                    """
                ),
                {
                    "artist": item.get("album_artist") or item.get("artist"),
                    "album": item.get("album"),
                    "adopt_release": _inherit_release,
                    "adopt_group": _inherit_group,
                },
            ).fetchone()
        if _row:
            _mapping = getattr(_row, "_mapping", None) or {}
            _stored_mbid = str(_mapping.get("musicbrainz_album_mbid") or "").strip()
            if _stored_mbid:
                _album_release_mbid = _stored_mbid
                # The folder that already holds the album is the layout source
                # of truth. A compilation's track rows can carry different
                # original years, so the folder year is safer than a tag year
                # for putting a new file back where the album already lives.
                try:
                    from services.downloads.download_organize_helpers import (
                        _extract_year_for_path,
                    )

                    _sibling_path = str(_mapping.get("file_path") or "")
                    _folder_year = _extract_year_for_path(
                        os.path.basename(os.path.dirname(_sibling_path))
                    )
                    if _folder_year == "Unknown":
                        _folder_year = _extract_year_for_path(
                            _mapping.get("release_year")
                            or _mapping.get("year")
                        )
                    if _folder_year != "Unknown":
                        _album_year = _folder_year
                except Exception:
                    _album_year = ""
    except Exception as exc:
        logger.debug(
            "Could not read the album's own release id — using the queued one",
            album=item.get("album"), error=str(exc),
        )

    if _album_year:
        # Every caller reads ``item["year"]`` for both the target folder and the
        # tags; mutating it here keeps them from disagreeing.
        item["year"] = _album_year
        resolved["year"] = _album_year

    if _album_release_mbid and _album_release_mbid != release_mbid:
        logger.info(
            "Missing-track import adopted the album's own release id",
            album=item.get("album"),
            queued_release=release_mbid or None,
            album_release=_album_release_mbid,
            reason="a different release id on one track splits the album in Navidrome",
        )
        release_mbid = _album_release_mbid
        # Persist it so a later pass (and the diagnostics) see the same answer.
        item["release_mbid"] = _album_release_mbid

    missing = [c for c in _ALBUM_LEVEL_COLUMNS if not resolved.get(c)]
    if release_mbid and missing:
        try:
            from services.enrichment.musicbrainz_service import (
                fetch_musicbrainz_release_metadata,
            )

            release = fetch_musicbrainz_release_metadata(release_mbid)
            if isinstance(release, dict):
                for column, value in _album_level_mb_fields(release).items():
                    if column not in resolved and str(value).strip() != "":
                        resolved[column] = value
                        if column in sources:
                            sources[column] = "MusicBrainz"
        except Exception as exc:
            logger.debug(
                "Album-level MB refresh failed — using stored values only",
                release_mbid=release_mbid,
                error=str(exc),
            )

    if not item.get(_SOURCE_MAP_LOGGED_KEY):
        item[_SOURCE_MAP_LOGGED_KEY] = True
        try:
            from helpers.logging_config import log_unified

            log_unified(
                f"[QUEUE] album metadata sources {_describe_album_source_map(sources)}",
                queue_id=item.get("id"),
                album=item.get("album"),
            )
        except Exception as _diag_exc:
            logger.debug(
                "Album metadata source map not written",
                error=str(_diag_exc),
            )

    return resolved


def _match_release_track(
    release: dict[str, Any], item: dict[str, Any]
) -> dict[str, Any] | None:
    tracks = release.get("tracks") or []
    if not isinstance(tracks, list) or not tracks:
        return None

    recording_mbid = str(item.get("recording_mbid") or "").strip()
    if recording_mbid:
        for track in tracks:
            if str(track.get("recording_mbid") or "").strip() == recording_mbid:
                return track

    title = normalize_string(item.get("title") or "")
    if title:
        for track in tracks:
            if normalize_string(str(track.get("title") or "")) == title:
                return track
    return None


def _resolve_missing_identity(
    item: dict[str, Any], file_path: str | None = None
) -> dict[str, Any]:
    from services.downloads.download_organize_helpers import _extract_year_for_path

    fills: dict[str, Any] = {}

    def _missing(key: str) -> bool:
        return item.get(key) in (None, "")

    def _fill_year(*values: Any) -> bool:
        for value in values:
            year = _extract_year_for_path(value)
            if year != "Unknown":
                fills["year"] = year
                return True
        return False

    if _missing("year"):
        _fill_year(item.get("release_year"), item.get("release_date"))

    if _missing("year") and "year" not in fills:
        stored = item.get("metadata")
        if isinstance(stored, str):
            try:
                stored = json.loads(stored or "{}")
            except Exception:
                stored = {}
        album_payload = stored.get("album_metadata") if isinstance(stored, dict) else None
        if isinstance(album_payload, dict):
            _fill_year(album_payload.get("releasedate"), album_payload.get("originalyear"))

    need_year = "year" not in fills and _missing("year")
    need_track = _missing("track_number")

    release_mbid = str(item.get("release_mbid") or item.get("release_id") or "").strip()
    if release_mbid and (need_year or need_track):
        try:
            from services.enrichment.musicbrainz_service import (
                fetch_musicbrainz_release_metadata,
            )

            release = fetch_musicbrainz_release_metadata(release_mbid)
        except Exception as exc:
            logger.debug(
                "Identity refresh failed — using stored values only",
                queue_id=item.get("id"),
                release_mbid=release_mbid,
                error=str(exc),
            )
            release = None
        if isinstance(release, dict):
            if need_year:
                _fill_year(
                    release.get("release_year"),
                    release.get("releasedate"),
                    release.get("original_year"),
                )
            if _missing("track_number"):
                match = _match_release_track(release, item)
                if match:
                    if match.get("track_number") not in (None, ""):
                        fills["track_number"] = match["track_number"]
                    if _missing("disc_number") and match.get("disc_number") not in (None, ""):
                        fills["disc_number"] = match["disc_number"]

    need_year = "year" not in fills and _missing("year")
    if (need_year or _missing("track_number")) and file_path and os.path.isfile(file_path):
        try:
            from services.downloads.download_scan_service import (
                _extract_discovered_metadata,
            )

            discovered = _extract_discovered_metadata(
                file_path, os.path.basename(file_path)
            ) or {}
        except Exception as exc:
            logger.debug(
                "Source-file identity read failed",
                queue_id=item.get("id"),
                error=str(exc),
            )
            discovered = {}
        if need_year and discovered.get("year"):
            _fill_year(discovered["year"])
        if _missing("track_number") and discovered.get("track_number") not in (None, ""):
            fills["track_number"] = discovered["track_number"]

    return fills


def _sniff_image_mime(data: bytes) -> str:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"


def _fetch_import_art(item: dict[str, Any]) -> Optional[tuple[bytes, str]]:
    url = str(item.get("cover_art_url") or "").strip()
    if url:
        try:
            import httpx

            resp = httpx.get(url, timeout=10)
            if resp.status_code == 200 and resp.content:
                return resp.content, _sniff_image_mime(resp.content)
        except Exception as exc:
            logger.debug(
                "Queue cover URL fetch failed",
                queue_id=item.get("id"), url=url, error=str(exc),
            )

    album = str(item.get("album") or "").strip()
    # The album page keys its art by the ALBUM artist, but a queue row can
    # carry the performer in either credit column (and a library copy is
    # often queued under the track artist). Ask under both, so stored /
    # Navidrome art for the target album is found regardless.
    preferred_artist = str(item.get("album_artist") or item.get("artist") or "").strip()
    artist_candidates: list[str] = []
    for value in (preferred_artist, str(item.get("artist") or "").strip()):
        if value and value not in artist_candidates:
            artist_candidates.append(value)

    if album and artist_candidates:
        try:
            from services.enrichment.album_art_service import (
                get_or_fetch_album_art,
                save_album_art_to_db,
            )
        except Exception:
            get_or_fetch_album_art = None
            save_album_art_to_db = None

        if get_or_fetch_album_art is not None:
            for lookup_artist in artist_candidates:
                try:
                    data, mime = get_or_fetch_album_art(lookup_artist, album)
                except Exception as exc:
                    logger.debug(
                        "Album art lookup failed",
                        queue_id=item.get("id"), artist=lookup_artist, album=album,
                        error=str(exc),
                    )
                    continue
                if not data:
                    continue
                # Mirror it under the album-artist key the album page reads, or
                # the page can keep showing a placeholder even though the
                # imported file got a cover.
                if (
                    preferred_artist
                    and lookup_artist != preferred_artist
                    and save_album_art_to_db is not None
                ):
                    try:
                        save_album_art_to_db(
                            preferred_artist, album, data, source="import",
                        )
                    except Exception:
                        pass
                return data, (mime or _sniff_image_mime(data))

    release_mbid = str(item.get("release_mbid") or item.get("release_id") or "").strip()
    if release_mbid:
        try:
            from api_clients.coverartarchive import get_release_front_image_bytes
            from services.enrichment.album_art_service import save_album_art_to_db

            data = get_release_front_image_bytes(release_mbid)
            if data:
                # Persist it too: otherwise the import embeds a cover the album
                # page still cannot find (it reads ``album_art``).
                if preferred_artist and album:
                    try:
                        save_album_art_to_db(
                            preferred_artist, album, data, source="import",
                        )
                    except Exception:
                        pass
                return data, _sniff_image_mime(data)
        except Exception as exc:
            logger.debug(
                "CAA art lookup failed",
                queue_id=item.get("id"), release_mbid=release_mbid, error=str(exc),
            )
    return None


def _new_import_track_id() -> str:
    """A unique placeholder id for a track inserted before the library import.

    The library/Navidrome import later ADOPTS this row by exact file path or
    recording MBID (``services.scanning.reconciliation.find_adoptable_track_id``)
    and moves it to the provider's real song id, preserving every column — so a
    placeholder id here does not create a duplicate row.
    """
    import uuid

    return f"dlimport-{uuid.uuid4().hex}"


#: Columns that describe a RELEASE, not a recording.
#:
#: ⚠️ They are only valid on a tracks row that belongs to that release. A
#: "replace this track" import can adopt a row on a DIFFERENT album (the library
#: copy path copies the owned file into /downloads, retags it and moves it back),
#: and writing these onto that row is the reported "added the MusicBrainz Release
#: ID and Release Group ID into the original Hottest 100 album".
#:
#: Track-level facts (recording_mbid, isrc, writer/composer, genres) are NOT
#: listed: they describe the performance and are the same on any album.
_ALBUM_IDENTITY_COLUMNS: frozenset[str] = frozenset({
    "musicbrainz_album_mbid",
    "musicbrainz_releasegroupid",
    "musicbrainz_albumtype",
    "musicbrainz_albumstatus",
    "musicbrainz_albumartistid",
    "release_title",
    "release_year",
    "releasecountry",
    "releasedate",
    "originalyear",
    "originaldate",
    "recordlabel",
    "catalognumber",
    "barcode",
    "media",
    "disctotal",
    "tracktotal",
    "musicbrainz_releasetrackid",
})

#: Tag-writer keys that describe the RELEASE/ALBUM rather than the recording.
#: They are withheld from a file's tags when the resolved row belongs to a
#: different album, matching the DB guard below: otherwise the retag would
#: rewrite the file's album and the next Navidrome import would re-home it into
#: the wrong compilation.
_ALBUM_TAG_FIELDS: frozenset[str] = _ALBUM_IDENTITY_COLUMNS | frozenset({
    "album",
    "album_artist",
    "albumartist",
    "release_mbid",
    "year",
})


def _apply_stored_metadata(
    item: dict[str, Any], file_path: str, *, allow_insert: bool = False
) -> bool:
    _album_level = _resolve_album_level_metadata(item)

    meta: dict[str, Any] = {
        "title": item.get("title"),
        "artist": item.get("artist"),
        "album": item.get("album"),
        "album_artist": item.get("album_artist") or item.get("artist"),
        "year": item.get("year"),
        "track_number": item.get("track_number"),
    }
    # One shared rule — see ``services.metadata.disc_number``. It was written
    # inline here first; the fingerprint and the queue's group-organize path now
    # need the same decision, and three copies would drift.
    from services.metadata.disc_number import stored_disc_number

    _disc_value = stored_disc_number(
        item.get("disc_number"), disc_total=_album_level.get("disctotal")
    )

    meta = {k: v for k, v in meta.items() if v not in (None, "")}
    if _disc_value is not None:
        meta["disc_number"] = _disc_value
    recording_mbid = item.get("recording_mbid")
    if recording_mbid:
        meta["recording_mbid"] = recording_mbid
    release_mbid = item.get("release_mbid") or item.get("release_id")
    if release_mbid:
        meta["release_mbid"] = release_mbid
    if item.get("musicbrainz_artistid"):
        meta["musicbrainz_artistid"] = item.get("musicbrainz_artistid")
    if item.get("musicbrainz_albumartistid"):
        meta["musicbrainz_albumartistid"] = item.get("musicbrainz_albumartistid")
    if item.get("musicbrainz_releasegroupid"):
        meta["musicbrainz_releasegroupid"] = item.get("musicbrainz_releasegroupid")

    for _col, _val in _album_level.items():
        meta.setdefault(_col, _val)

    _stored: dict[str, Any] = {}
    try:
        _stored = item.get("metadata") or {}
        if isinstance(_stored, str):
            try:
                _stored = json.loads(_stored) or {}
            except Exception:
                _stored = {}
        if isinstance(_stored, dict):
            if _stored.get("writer"):
                meta["writer"] = str(_stored["writer"])
            # ⭐ The three credited writing roles are separate columns on the
            # track page and separate frames in the file. A queued album track
            # already carries them from the release payload; read all three so
            # an import does not drop the composer/lyricist it was given.
            if _stored.get("composer"):
                meta["composer"] = str(_stored["composer"])
            if _stored.get("lyricist"):
                meta["lyricist"] = str(_stored["lyricist"])
            if _stored.get("is_cover"):
                meta["is_cover"] = 1
                if _stored.get("original_cover_artist"):
                    meta["original_cover_artist"] = str(_stored["original_cover_artist"])
            if _stored.get("musicbrainz_genres"):
                meta["musicbrainz_genres"] = str(_stored["musicbrainz_genres"])
            if _stored.get("work_mbid"):
                meta["musicbrainz_workid"] = str(_stored["work_mbid"])
                # The tag writer's key; without it the DB got the work id but
                # the FILE never did, so the next import read it back empty.
                meta["work_mbid"] = str(_stored["work_mbid"])
            if _stored.get("isrc"):
                meta["isrc"] = str(_stored["isrc"])
            if _stored.get("tracktotal"):
                meta["tracktotal"] = str(_stored["tracktotal"])
            if _stored.get("musicbrainz_artistid"):
                meta["musicbrainz_artistid"] = str(_stored["musicbrainz_artistid"])
            # The release-TRACK id is per release and the queue writer persists
            # it with the rest of the release payload. Reading it here means a
            # fully-resolved queue row needs no MusicBrainz call, and only a row
            # that lacks it (e.g. a library copy) triggers the refresh.
            if _stored.get("musicbrainz_releasetrackid"):
                meta["musicbrainz_releasetrackid"] = str(
                    _stored["musicbrainz_releasetrackid"]
                )
            if _stored.get("release_track_mbid"):
                meta["musicbrainz_releasetrackid"] = str(
                    _stored["release_track_mbid"]
                )
    except Exception as _stored_exc:
        logger.debug("Stored MB metadata parse failed", queue_id=item.get("id"), error=str(_stored_exc))

    _album_genre_fill = str(
        _album_level.get("musicbrainz_album_genres") or ""
    ).strip()
    if not _album_genre_fill and isinstance(_stored, dict) and not str(
        _stored.get("musicbrainz_genres") or ""
    ).strip():
        _album_genre_fill = str(
            (_stored.get("album_metadata") or {}).get("musicbrainz_album_genres") or ""
        ).strip()

    _track_missing = [
        _k for _k in (
            "isrc", "tracktotal", "musicbrainz_artistid",
            # ⭐ WRITER / COMPOSER / LYRICIST. The reported download import left
            # all three empty: only ``writer`` was ever copied from the queue
            # row, and the release refresh below asked for isrc/tracktotal/
            # artist-id only. The release tracklist already carries all three
            # fields, so this costs no extra request.
            "writer", "composer", "lyricist",
            # ⭐ THE RELEASE-TRACK ID MUST FOLLOW THE TARGET RELEASE.
            #
            # Reported: "when the downloader copies a track from another item in
            # the collection, it doesn't update MBIDs to the new release ... it
            # keeps the original that it's copied." A copied file arrives still
            # carrying the SOURCE release's MUSICBRAINZ_RELEASETRACKID — a
            # position on a release the copy no longer belongs to. It is never
            # read from the queue row, so it must be resolved from the release
            # tracklist here.
            "musicbrainz_releasetrackid",
            # ⭐ WORK + GENRES. The MusicBrainz track entry already carries the
            # work id and its genres; neither was copied, so a downloaded file
            # showed empty "Work ID" and "Genres" after import even though the
            # release lookup had just returned them.
            "musicbrainz_workid", "musicbrainz_genres",
        )
        if not meta.get(_k)
    ]
    if _track_missing and release_mbid:
        try:
            from services.enrichment.musicbrainz_service import (
                fetch_musicbrainz_release_metadata,
            )

            _release = fetch_musicbrainz_release_metadata(release_mbid)
            _match = (
                _match_release_track(_release, item)
                if isinstance(_release, dict)
                else None
            )
            if _match:
                _fills = {
                    "isrc": _match.get("isrc"),
                    "tracktotal": _match.get("tracktotal"),
                    "musicbrainz_artistid": _match.get("artist_mbid"),
                    "writer": _match.get("writer"),
                    "composer": _match.get("composer"),
                    "lyricist": _match.get("lyricist"),
                    "musicbrainz_releasetrackid": _match.get("release_track_mbid"),
                    "musicbrainz_workid": _match.get("work_mbid"),
                    "musicbrainz_genres": _match.get("musicbrainz_genres"),
                }
                for _k in _track_missing:
                    if _fills.get(_k) not in (None, ""):
                        meta[_k] = str(_fills[_k])
                if _match.get("is_cover") and not meta.get("is_cover"):
                    meta["is_cover"] = 1
                # The tag writer's key is ``work_mbid``; the DB column is
                # ``musicbrainz_workid``. Keep both in step.
                if meta.get("musicbrainz_workid"):
                    meta["work_mbid"] = meta["musicbrainz_workid"]
            elif "musicbrainz_releasetrackid" in _track_missing:
                # ⚠️ A POSITION THAT CANNOT BE RESOLVED MUST BE CLEARED, not
                # inherited. A library copy arrives carrying the SOURCE album's
                # release-track id; if the target release's tracklist has no
                # matching track this import writes nothing, so the file keeps
                # describing a position on a release it no longer belongs to.
                # Empty is the honest value here.
                meta["musicbrainz_releasetrackid"] = ""
        except Exception as _track_exc:
            logger.debug(
                "Track-level MB enrichment refresh failed — stored values only",
                queue_id=item.get("id"),
                release_mbid=release_mbid,
                error=str(_track_exc),
            )

    # ⚠️ ONE shared MusicBrainz service per import, not one per lookup. Each
    # ``get_shared_mb_service()`` is cheap, but the CLIENT is what caches the
    # recording fetches process-wide — resolving it once keeps both refreshes
    # below on the same client and makes the number of lookups predictable.
    _mb_service: Any = None

    def _mb() -> Any:
        nonlocal _mb_service
        if _mb_service is None:
            from services.enrichment.musicbrainz_service import get_shared_mb_service

            _mb_service = get_shared_mb_service()
        return _mb_service

    # A single-song download often has a recording id but no release id. Fetch
    # the ROLE-AWARE credits straight from the recording (the work relations
    # distinguish composer from lyricist, which a flat "composers" list cannot).
    #
    # ⚠️ ONLY when no release was supplied. If a release WAS supplied but its
    # fetch failed (MB down), retrying the same server once per track is a
    # network storm for no new information — the release path has already
    # tried and the stored values stand.
    _role_missing = [
        _k for _k in ("writer", "composer", "lyricist") if not meta.get(_k)
    ]
    if _role_missing and recording_mbid and not release_mbid:
        try:
            _roles = _mb().get_credit_roles_for_recording(str(recording_mbid)) or {}
            for _k in _role_missing:
                _names = _roles.get(_k) or []
                if _names:
                    meta[_k] = ", ".join(str(n) for n in _names if str(n).strip())
        except Exception as _role_exc:
            logger.debug(
                "Recording credit-role refresh failed — stored values only",
                queue_id=item.get("id"),
                recording_mbid=recording_mbid,
                error=str(_role_exc),
            )

    # ⭐ ISRC + ARTIST MBID FROM THE RECORDING ITSELF.
    #
    # Reported: an imported download still showed
    #   MusicBrainz Artist ID: empty -> 142b343d-bf5a-428c-a64f-6d1a7566bbe9
    #   ISRC:                  empty -> US5TA1800090
    # Both are RECORDING-level facts, but every fill above comes from a RELEASE
    # tracklist, and that whole block is gated on ``release_mbid``. A
    # single-track download routinely has a recording MBID and no release, so
    # nothing ever filled them.
    #
    # ⚠️ THE RELEASE TRACK ID IS NOT FILLED HERE, and must not be. It names a
    # POSITION on one specific release; inventing one from the recording would
    # stamp a position on an album the file may not belong to. Only a release
    # tracklist (above) or the album import may write it.
    #
    # The recording fetch is cached by the client, so when the role refresh
    # above already read this recording this costs no extra request.
    _recording_fillable = [
        _k for _k in ("isrc", "musicbrainz_artistid") if not meta.get(_k)
    ]
    if _recording_fillable and recording_mbid:
        try:
            _identity = _mb().get_track_identity_for_recording(
                str(recording_mbid)
            ) or {}
            for _k in _recording_fillable:
                if _identity.get(_k) not in (None, ""):
                    meta[_k] = str(_identity[_k])
        except Exception as _ident_exc:
            logger.debug(
                "Recording identity refresh failed — stored values only",
                queue_id=item.get("id"),
                recording_mbid=recording_mbid,
                error=str(_ident_exc),
            )

    if not meta:
        return False

    # Resolve the library row BEFORE writing file tags: the same album-identity
    # guard the DB payload uses must also protect the file's album tags.
    _resolved_track_id: str | None = None
    _existing_album = ""
    _album_identity_mismatch = False
    _meta_album = str(meta.get("album") or "").strip()
    if recording_mbid or release_mbid or file_path:
        try:
            _resolved = _resolve_track_id_for_import(
                file_path=file_path,
                recording_mbid=recording_mbid,
                release_mbid=release_mbid,
                artist=meta.get("artist"),
                title=meta.get("title"),
                album=meta.get("album"),
                replace_track_id=(
                    str(item.get("replace_track_id") or "").strip() or None
                ),
                with_album=True,
            )
        except Exception as exc:
            logger.debug(
                "Could not resolve import track row", queue_id=item.get("id"),
                error=str(exc),
            )
            _resolved = None
        # Tolerate a bare id from older/patched callers.
        if isinstance(_resolved, tuple):
            _resolved_track_id = _resolved[0]
            _existing_album = str(_resolved[1] or "")
        elif _resolved:
            _resolved_track_id = str(_resolved)
        _row_album = str(_existing_album or "").strip().casefold()
        _meta_album_key = _meta_album.strip().casefold()
        _album_identity_mismatch = bool(
            _row_album and _meta_album_key and _row_album != _meta_album_key
        )
        if _album_identity_mismatch:
            _withheld_tags = [
                _c for _c in _ALBUM_TAG_FIELDS if _c in meta
            ]
            for _c in _withheld_tags:
                meta.pop(_c, None)
            if _withheld_tags:
                logger.info(
                    "Import kept the row's own album tags — this release "
                    "belongs to a different album",
                    queue_id=item.get("id"),
                    row_album=_existing_album,
                    import_album=_meta_album,
                    withheld=_withheld_tags[:6],
                )

    _tags_written = False
    try:
        from services.metadata.file_write_policy import allow_download_import_tags
        from services.metadata.tag_file_service import update_file_metadata

        # Downloaded imports are tagged by default; the library file-write
        # switches (update_on_files) do not apply to the import itself.
        meta = allow_download_import_tags(meta)
        _tags_written = bool(update_file_metadata(file_path, meta))
    except Exception as exc:
        logger.warning(
            "Could not apply stored metadata to file",
            queue_id=item.get("id"), path=file_path, error=str(exc),
        )
    if not _tags_written:
        logger.warning(
            "Imported file keeps its downloaded tags — tag write failed or was skipped",
            queue_id=item.get("id"), path=file_path,
        )

    try:
        _art = None
        if not _album_identity_mismatch and os.path.isfile(file_path):
            _art = _fetch_import_art(item)
        if _art:
            from services.metadata.tag_file_service import embed_album_art
            _art_bytes, _art_mime = _art
            embed_album_art(file_path, _art_bytes, _art_mime)
    except Exception as _art_exc:
        logger.warning("Album art embed skipped", queue_id=item.get("id"), error=str(_art_exc))

    try:
        _db_payload: dict[str, Any] = {}
        _mb_cols = {
            "writer", "composer", "lyricist",
            "is_cover", "original_cover_artist", "musicbrainz_genres",
            "musicbrainz_workid", "recording_mbid", "release_mbid",
            "musicbrainz_artistid", "musicbrainz_albumartistid",
            "musicbrainz_releasegroupid", "musicbrainz_albumtype", "musicbrainz_albumstatus",
            "releasecountry", "originalyear", "originaldate", "releasedate",
            "release_title", "release_year",
            "disctotal", "recordlabel", "catalognumber", "barcode", "media",
            "isrc", "tracktotal", "musicbrainz_album_mbid",
            # ⚠️⚠️ THE RELEASE-TRACK ID WAS RESOLVED, WRITTEN TO THE FILE, AND
            # THEN THROWN AWAY HERE.
            #
            # Reported: "the Recording ID and Release Track ID aren't populating
            # when importing from soulseek." The import fetches the release,
            # matches this track's position, fills `musicbrainz_releasetrackid`
            # into `meta`, writes it into the file tags — and this allow-list,
            # which is what reaches `insert_or_update_track`, did not contain the
            # column. So `tracks.musicbrainz_releasetrackid` stayed NULL and the
            # value only appeared later, when a Navidrome import read the tag
            # back off the file.
            "musicbrainz_releasetrackid",
            # The legacy alias the album review reads as "Recording ID". Kept in
            # step with `recording_mbid` (which IS in this list) so the review
            # stops proposing a value the import already stored.
            "mbid",
        }
        # ⚠️⚠️ RELEASE IDENTITY BELONGS TO ONE ALBUM — DO NOT STAMP IT ON ANOTHER.
        #
        # REPORTED (Grinspoon - Repeat):
        #   file : .../Various Artists/Hottest 100/Hottest 100 (1997)/63 - ....mp3
        #   row  : gained MTV Alternative Nation's MusicBrainz Release ID,
        #          Release Group ID and Release Name.
        #
        # The row was the RIGHT one (the file really is in Hottest 100), but
        # every album-level field in ``_mb_cols`` comes from the QUEUE ROW's
        # release — and the queue was created while viewing MTV. So the path and
        # the release identity came from different albums, and the allow-list
        # below wrote all of them unconditionally.
        #
        # ⚠️ THIS BLOCK USED TO RUN BEFORE THE ROW WAS RESOLVED, so it could not
        # see the row's own album. It now runs after ``_resolve_track_id_for_import``
        # (below) which reports that album.
        for _col in _mb_cols:
            if meta.get(_col) in (None, ""):
                continue
            _db_payload[_col] = meta[_col]

        # ``disc_number`` is decided ONCE above by ``stored_disc_number``.
        # Empty means "single-disc release: clear the position", and that clear
        # must reach the DB. Falling back to the queue row's raw "1" below
        # re-added the stray disc and split a single-disc album into a
        # phantom "Disc 1" group on the album page.
        if _disc_value is not None:
            _db_payload["disc_number"] = _disc_value or None

        # The recording id has two spellings in the schema; a writer that sets
        # only one leaves the other stale, and the album review reads `mbid`
        # while everything else reads `recording_mbid`.
        if _db_payload.get("recording_mbid") and not _db_payload.get("mbid"):
            _db_payload["mbid"] = _db_payload["recording_mbid"]

        # ⭐ A TRACK'S OWN GENRE EVIDENCE MUST NOT BE OVERWRITTEN BY THE ALBUM
        # LIST. Only a track with no MusicBrainz genres of its own may take the
        # album fill (or the track-level fallback when the album fetch skipped).
        _own_mb_genres = (
            str((_stored.get("musicbrainz_genres") if isinstance(_stored, dict) else "") or "")
            .strip()
        )
        if not _own_mb_genres:
            # Importers write provider evidence, never the final consensus
            # ``genres`` column. The canonical pipeline below resolves the final
            # value (or the next scan does) with provenance.
            if _album_genre_fill and not _db_payload.get("musicbrainz_genres"):
                _fill_list = [
                    g.strip()
                    for g in re.split(r"[,;/\\]+", _album_genre_fill)
                    if g.strip()
                ]
                if _fill_list:
                    _db_payload["musicbrainz_genres"] = json.dumps(
                        _fill_list, ensure_ascii=False
                    )
            if (
                not _db_payload.get("musicbrainz_genres")
                and meta.get("musicbrainz_genres")
            ):
                _db_payload["musicbrainz_genres"] = str(meta["musicbrainz_genres"])
            _db_payload.pop("genres", None)

        if release_mbid and not _db_payload.get("musicbrainz_album_mbid"):
            _db_payload["musicbrainz_album_mbid"] = release_mbid

        if recording_mbid or release_mbid or file_path:
            # The row was resolved above so the file-tag guard could run first.
            _track_id = _resolved_track_id
            if _track_id:
                _db_payload["id"] = _track_id
            elif allow_insert:
                # ⭐ A BRAND-NEW album has no ``tracks`` row yet at import time —
                # the library/Navidrome import creates it later. The
                # update-only path therefore threw the resolved album-level
                # metadata (Release Name, Release Year, album type, MBIDs,
                # genres …) away, and the later import never learned it, so
                # those columns stayed NULL while everything carried by the
                # FILE tags came back. Insert the row NOW, with the FINAL
                # (post-move) path; the library import adopts it by path or
                # recording MBID (``find_adoptable_track_id``).
                _track_id = _new_import_track_id()
                _db_payload["id"] = _track_id
                _db_payload["file_path"] = file_path
                for _col in (
                    "title", "artist", "album", "album_artist", "year",
                    "track_number", "duration",
                ):
                    _val = meta.get(_col)
                    if _val in (None, ""):
                        _val = item.get(_col)
                    if _val not in (None, ""):
                        _db_payload.setdefault(_col, _val)

            if _track_id:
                # ⭐ WITHHOLD RELEASE IDENTITY FROM A ROW ON ANOTHER ALBUM.
                #
                # Everything above built ``_db_payload`` from THIS import's
                # release. That is right only when the adopted row belongs to
                # that album. A library-copy import ("copy the owned file into
                # /downloads, retag, move it back") deliberately adopts a row on
                # a DIFFERENT album, and stamping MTV's Release ID / Group ID /
                # Release Name onto a Hottest 100 row is the reported defect.
                #
                # Withheld: the album-level identity columns. Kept: track-level
                # facts (recording_mbid, isrc, credits, genres) — those describe
                # the PERFORMANCE, which is the same on any album.
                if _album_identity_mismatch:
                    withheld_cols = _ALBUM_IDENTITY_COLUMNS | {"release_mbid"}
                    for _c in list(_db_payload):
                        if _c in withheld_cols:
                            _db_payload.pop(_c, None)
                from db.repositories.tracks import insert_or_update_track
                insert_or_update_track(_track_id, _db_payload)
                # Canonical final genre value with provenance when provider
                # evidence is already present in this payload.
                try:
                    from services.enrichment.genre_finalise import (
                        source_map_for_row,
                    )
                    from services.enrichment.genre_pipeline import run_genre_pipeline
                    from sqlalchemy import text as _sql_text

                    _source_map = source_map_for_row(_db_payload)
                    if _source_map:
                        _result = run_genre_pipeline(
                            _source_map,
                            max_genres=3,
                            album_title=str(_db_payload.get("album") or ""),
                            track_title=str(_db_payload.get("title") or ""),
                            row=_db_payload,
                            album_context={"album": str(_db_payload.get("album") or "")},
                        )
                        _genres = list(_result.get("genres") or [])
                        if _genres:
                            _params = {
                                "genres": ", ".join(_genres),
                                "groups": json.dumps(
                                    _result.get("genre_source_groups") or {},
                                    ensure_ascii=False,
                                ),
                                "id": _track_id,
                            }
                            with db_session() as _genre_session:
                                _genre_session.execute(
                                    _sql_text(
                                        "UPDATE tracks SET genres = :genres, "
                                        "genre_source = 'popularr_generated', "
                                        "genre_source_groups = :groups, "
                                        "genre_pipeline_version = '3' "
                                        "WHERE CAST(id AS TEXT) = :id"
                                    ),
                                    _params,
                                )
                except Exception as _genre_exc:
                    logger.debug(
                        "Download import canonical genre resolution failed",
                        queue_id=item.get("id"), error=str(_genre_exc),
                    )
    except Exception as exc:
        logger.debug("Could not persist MB metadata to tracks table", queue_id=item.get("id"), error=str(exc))

    return _tags_written


def persist_import_metadata(queue_id: Any, target_path: str) -> bool:
    """Persist a queue row's release metadata onto the landed library row.

    Shared by the AUTOMATIC completion path and the MANUAL organize paths so a
    manually organized album gets the same DB write — including the
    ``release_title`` / ``release_year`` insert for a brand-new album, whose
    ``tracks`` row the library/Navidrome import has not created yet.

    Returns the tag-write outcome (``_apply_stored_metadata``'s contract).
    """
    try:
        if queue_id is None or not target_path:
            return False
        from db.repositories.queue import get_queue_item

        item = get_queue_item(int(queue_id)) or {}
        if not item:
            return False
        outcome = bool(
            _apply_stored_metadata(dict(item), str(target_path), allow_insert=True)
        )
        _apply_album_lookup_skip_intent(item)
        return outcome
    except Exception as exc:
        logger.debug(
            "Could not persist import metadata",
            queue_id=queue_id,
            path=target_path,
            error=str(exc),
        )
        return False


def _apply_album_lookup_skip_intent(item: dict[str, Any]) -> None:
    """Apply an "import as album" skip-lookup intent now that tracks exist.

    The Exportify "import as album" path queues rows with
    ``metadata.album_lookup_skip = true``. The setter (``set_album_lookup_skip``)
    is an ``UPDATE tracks`` scoped to the album, so it can only run once the
    imported file's ``tracks`` row exists — which is exactly here, after
    ``_apply_stored_metadata`` has inserted/updated it. Without this, the album
    would be MB/Discogs-searched even though the user asked not to.
    """
    try:
        raw = item.get("metadata")
        if isinstance(raw, str):
            import json as _json

            raw = _json.loads(raw or "{}")
        if not isinstance(raw, dict) or not raw.get("album_lookup_skip"):
            return
        album = str(item.get("album") or "").strip()
        if not album:
            return
        album_artist = str(
            item.get("album_artist") or item.get("artist") or ""
        ).strip()
        if not album_artist:
            return
        from services.metadata.album_lookup_skip_service import set_album_lookup_skip

        set_album_lookup_skip(album_artist, album, True)
    except Exception as exc:
        logger.debug(
            "Could not apply the album lookup-skip intent",
            queue_id=item.get("id"),
            error=str(exc),
        )


def _resolve_track_id_for_import(
    *,
    file_path: str,
    recording_mbid: str | None,
    release_mbid: str | None,
    artist: str | None,
    title: str | None,
    album: str | None = None,
    replace_track_id: str | None = None,
    with_album: bool = False,
) -> Any:
    """The tracks row this imported file should update (or None for a new row).

    ``with_album=True`` returns ``(track_id, row_album)`` instead of just the id.
    The caller needs the row's OWN album to decide whether this import's release
    identity (Release ID / Group ID / Release Name) describes the release that
    row belongs to — see ``_ALBUM_IDENTITY_COLUMNS``.

    ⚠️ A RECORDING MBID IS NOT ALBUM IDENTITY. ``recording_mbid`` is identical
    on every album that contains the same recording, so the old fallback
    resolved the SOURCE album's row for a library COPY and wrote the target
    album's metadata onto it — the reported "new tracks copied from existing
    files are just updating the metadata of the original files". A fallback row
    is therefore adopted only when it is this file's own row: the path matches,
    the row has no path yet (a placeholder), the file it points at is gone, or
    the queue row explicitly replaces that track.
    """

    def _norm(value: Any) -> str:
        raw = str(value or "").strip()
        if not raw:
            return ""
        return os.path.normcase(os.path.normpath(raw))

    wanted_path = _norm(file_path)
    replace_id = str(replace_track_id or "").strip()
    wanted_album = str(album or "").strip().casefold()

    def _adoptable(row: Any) -> bool:
        if row is None:
            return False
        candidate_id = str(row[0] or "").strip()
        candidate_path = _norm(row[1])
        candidate_album = str(row[2] or "").strip().casefold()
        if candidate_id and candidate_id == replace_id:
            return True
        if wanted_album and candidate_album and candidate_album != wanted_album:
            # ⚠️⚠️ A ROW ON A DIFFERENT ALBUM IS NEVER THIS TRACK'S ROW.
            #
            # Reported: a "Redownload correct version" queued for a track on
            # "MTV Alternative Nation" updated the rows to
            # "Triple J's Hottest 100" instead. The same RECORDING appears on
            # both compilations, so the recording_mbid lookup returned the
            # Triple J row, and the catch-all below ("its file is missing, so it
            # must be stale metadata for our track") then approved it — because
            # the stored path is a CONTAINER path and never exists on the host,
            # making that branch true for EVERY row.
            #
            # Album identity is the one thing the caller always knows. If the
            # row names a DIFFERENT album, adopting it re-homes the import.
            return False
        if not candidate_path:
            return True  # placeholder: it exists to be adopted by this import
        if wanted_path and candidate_path == wanted_path:
            return True
        # Same album, different filename: the row is this track and the import
        # is MOVING/renaming its file. Updating it is correct.
        if wanted_album and candidate_album == wanted_album:
            return True
        # ⚠️ ONLY WHEN THE ALBUM IS UNKNOWN. A row pointing at a missing file was
        # meant to mean "stale metadata for the track we are importing", but a
        # missing path cannot distinguish that from another album's row (see
        # above). With no album to compare, adopt it; with one, the check above
        # has already decided.
        return not wanted_album and not os.path.exists(str(row[1]))

    def _result(row: Any) -> Any:
        """``(id, album)`` or ``id``, per ``with_album``."""
        if row is None:
            return (None, None) if with_album else None
        tid = str(row[0])
        return (tid, str(row[2] or "").strip()) if with_album else tid

    try:
        with db_session() as session:
            if file_path:
                row = session.execute(
                    text("SELECT id, file_path, album FROM tracks WHERE file_path = :p LIMIT 1"),
                    {"p": file_path},
                ).fetchone()
                if row:
                    return _result(row)
            if recording_mbid:
                # ⚠️ SAME RECORDING IS NOT THE SAME RELEASE.
                #
                # ``recording_mbid`` is identical on every album containing the
                # recording, so ``LIMIT 1`` with no ordering returned an
                # ARBITRARY row — whichever the planner happened to yield. The
                # function's own docstring warns about exactly this, yet the
                # query still trusted the mbid to pick the row.
                #
                # Two rows can match (MTV Alternative Nation and Triple J's
                # Hottest 100 both carry the song), so ORDER BY prefers:
                #   1. the row being replaced (the whole point of a redownload);
                #   2. the row on the album this import targets;
                #   3. the one with a release identity, then a stable id.
                # The album-preference is the fix: it makes the choice
                # DETERMINISTIC and correct instead of arbitrary.
                row = session.execute(
                    text(
                        """
                        SELECT id, file_path, album FROM tracks
                        WHERE recording_mbid = :m
                        ORDER BY
                            CASE WHEN CAST(id AS TEXT) = :replace_id THEN 0 ELSE 1 END,
                            CASE WHEN LOWER(COALESCE(album, '')) = LOWER(:album) THEN 0 ELSE 1 END,
                            id
                        LIMIT 1
                        """
                    ),
                    {
                        "m": recording_mbid,
                        "replace_id": replace_id,
                        "album": str(album or "").strip(),
                    },
                ).fetchone()
                if _adoptable(row):
                    return _result(row)
            if artist and title:
                # Match EITHER credit column: on a Various Artists compilation
                # the performer is in ``artist`` while ``album_artist`` is
                # "Various Artists". A COALESCE(album_artist, artist) lookup
                # missed the existing row and created a duplicate on import.
                sql = """
                    SELECT id, file_path, album FROM tracks
                    WHERE (
                            LOWER(COALESCE(NULLIF(artist, ''), album_artist)) = LOWER(:a)
                         OR LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = LOWER(:a)
                    )
                      AND LOWER(title) = LOWER(:t)
                """
                params: dict[str, Any] = {"a": artist, "t": title}
                if str(album or "").strip():
                    sql += " AND LOWER(COALESCE(album, '')) = LOWER(:album)"
                    params["album"] = album
                sql += " LIMIT 1"
                row = session.execute(text(sql), params).fetchone()
                if _adoptable(row):
                    return _result(row)
    except Exception:
        pass
    return (None, None) if with_album else None


def _move_and_import(item: dict[str, Any], abs_path: str, match_source: str) -> dict[str, Any]:
    queue_id = item.get("id")

    try:
        with db_session() as session:
            result = session.execute(
                text("""
                    UPDATE download_queue
                    SET status = 'moving', updated_at = CURRENT_TIMESTAMP
                    WHERE id = :qid AND status = 'downloading'
                """),
                {"qid": queue_id},
            )
            if result.rowcount == 0:
                return {"success": False, "error": "already_claimed"}
    except Exception as exc:
        return {"success": False, "error": str(exc)}

    def _reset_to_downloading(reason: str) -> None:
        try:
            from db.repositories.queue import update_queue_item
            update_queue_item(queue_id, status="downloading")
        except Exception:
            pass

    try:
        from db.repositories.queue import update_queue_item
        from services.downloads.download_organize_helpers import move_track_to_library
        from services.downloads.download_verification_service import (
            mark_queue_item_moved,
            verify_file_in_music,
        )

        if not abs_path or not os.path.isfile(abs_path) or os.path.getsize(abs_path) == 0:
            _reset_to_downloading(f"source file missing before copy: {abs_path}")
            return {"success": False, "error": "source_file_missing"}

        try:
            _identity = _resolve_missing_identity(item, abs_path)
        except Exception:
            _identity = {}
        if _identity:
            item.update(_identity)
            try:
                update_queue_item(queue_id, **_identity)
            except Exception:
                pass

        # Capture the OLD file path BEFORE anything can adopt/update its row.
        # The import may resolve the old track by recording MBID and move its
        # file_path to the new file; the cleanup still has to remove the old
        # file from the path it had at queue time.
        _replace_path = _replaced_track_file_path(item)

        _apply_stored_metadata(item, abs_path)

        track = {
            "file_path": abs_path,
            "artist": item.get("artist"),
            "title": item.get("title"),
            "track_number": item.get("track_number"),
            "disc_number": item.get("disc_number"),
        }
        release_metadata = {
            "album_artist": item.get("album_artist") or item.get("artist"),
            "album": item.get("album"),
            "year": item.get("year"),
        }

        move_result = move_track_to_library(
            track,
            release_metadata,
            _MUSIC_ROOT,
            # A redownload-for-a-better-version may resolve to the SAME path as
            # the old file. Move that aside and replace it instead of treating
            # the new version as a duplicate.
            replace_path=_replace_path,
        )
        if not move_result.get("success"):
            _reset_to_downloading(f"move failed: {move_result.get('error')}")
            return move_result

        target_path = move_result.get("target_path")
        if not target_path:
            _reset_to_downloading("move returned no target path")
            return {"success": False, "error": "missing target path"}

        if os.path.isfile(target_path):
            # ``allow_insert`` only on this POST-MOVE call: it carries the final
            # library path, so a newly downloaded album gets its tracks row (and
            # its Release Name/Year) immediately, and the pre-move call above is
            # still update-only (its path is the download folder, which would
            # defeat path adoption later).
            _apply_stored_metadata(item, target_path, allow_insert=True)

        if not item.get("duration"):
            duration = _extract_duration_seconds(target_path) or _extract_duration_seconds(abs_path)
            if duration:
                try:
                    update_queue_item(queue_id, duration=duration)
                except Exception:
                    pass

        try:
            from helpers.logging_config import log_activity

            log_activity(
                "verification",
                "Download complete. Verifying the file...",
                queue_id=queue_id,
                transfer_id=item.get("slskd_transfer_id"),
                path=str(target_path or "")[:200],
            )
        except Exception:
            pass
        verify_result = verify_file_in_music(queue_id, target_path)
        file_exists = (
            bool(target_path)
            and os.path.isfile(target_path)
            and os.path.getsize(target_path) > 0
        )
        try:
            from helpers.logging_config import log_activity

            _activity_ids = {
                "queue_id": queue_id,
                "transfer_id": item.get("slskd_transfer_id"),
                "path": str(target_path or "")[:200],
            }
            if verify_result.get("success") or file_exists:
                log_activity(
                    "verification",
                    "Verification passed.",
                    **_activity_ids,
                )
            else:
                log_activity(
                    "verification",
                    f"Verification failed: {verify_result.get('error') or 'unknown reason'}",
                    **_activity_ids,
                )
        except Exception:
            pass

        if verify_result.get("success") or file_exists:
            try:
                from services.downloads.download_organize_helpers import dedupe_library_folder
                dedupe_library_folder(os.path.dirname(target_path), keep_path=target_path)
            except Exception:
                pass

            try:
                mark_queue_item_moved(queue_id, target_path)
                update_queue_item(
                    queue_id,
                    status="imported",
                    music_file_path=target_path,
                    file_path=target_path,
                    found_filename=os.path.basename(target_path),
                    copied_individually=1,
                    copied_individually_at=datetime.now().isoformat(),
                )
            except Exception as exc:
                _reset_to_downloading(f"status update failed: {exc}")
                return {"success": False, "error": str(exc)}

            # The new version is verified and the queue row is imported — only
            # NOW is it safe to remove the old library version this redownload
            # was explicitly queued to replace.
            try:
                _delete_replaced_track(
                    item, target_path, replace_path=_replace_path
                )
            except Exception as exc:
                logger.warning(
                    "Replaced-track cleanup failed",
                    queue_id=queue_id,
                    replace_track_id=item.get("replace_track_id"),
                    error=str(exc),
                )

            # ⭐ RE-DERIVE THIS ALBUM'S LOCAL FINDINGS.
            #
            # The row now exists but the album's duplicate verdicts and
            # missing-track list are both stale:
            #   * a copy that only appeared now has no Keep/Delete verdict
            #     until something re-scores the album (the reported "duplicate
            #     tracks aren't easily showing the correct and wrong one");
            #   * the missing list still contains the track just imported.
            #
            # Both are DATABASE-ONLY reads, so this is deliberately NOT
            # ``run_album_pipeline``: that starts with a Navidrome import, which
            # would run before Navidrome has re-scanned the new file and match
            # nothing, and costs a full popularity pass per album.
            #
            # Debounced per album, so an N-track import runs it once, after the
            # last track. Fire-and-forget: a failure here must not affect the
            # import, which has already succeeded.
            try:
                from services.metadata.album_findings_refresh_service import (
                    schedule_album_findings_refresh,
                )

                schedule_album_findings_refresh(
                    str(item.get("album_artist") or item.get("artist") or ""),
                    str(item.get("album") or ""),
                )
            except Exception as exc:
                logger.debug(
                    "Could not schedule album findings refresh",
                    queue_id=queue_id,
                    error=str(exc),
                )

            try:
                from helpers.logging_config import log_activity

                log_activity(
                    "import",
                    "Imported successfully.",
                    queue_id=queue_id,
                    transfer_id=item.get("slskd_transfer_id"),
                    path=str(target_path or "")[:200],
                )
            except Exception:
                pass
            return {"success": True, "target_path": target_path}

        try:
            from db.repositories.queue import mark_failed
            mark_failed(queue_id, f"Move verification failed: {verify_result.get('error')}")
        except Exception:
            pass
        return {"success": False, "error": verify_result.get("error")}

    except Exception as exc:
        _reset_to_downloading(f"unhandled error: {exc}")
        return {"success": False, "error": str(exc)}


def _sync_download_progress(active: list[dict[str, Any]], downloading: list[dict[str, Any]]) -> None:
    if not active or not downloading:
        return

    transfer_by_key: dict[str, dict[str, Any]] = {}
    for t in active:
        filename = _normalize_transfer_key(t.get("filename") or "")
        if filename:
            transfer_by_key[filename] = t
            transfer_by_key[os.path.basename(filename)] = t

    for item in downloading:
        found_fn = (item.get("found_filename") or "").strip()
        found_norm = _normalize_transfer_key(found_fn)
        if not found_norm:
            continue
        transfer = (
            transfer_by_key.get(found_norm)
            or transfer_by_key.get(os.path.basename(found_norm))
        )
        if not transfer:
            continue
        try:
            from db.repositories.queue import record_download_progress
            record_download_progress(
                item.get("id"),
                progress=transfer.get("progress"),
                speed=transfer.get("averageSpeed"),
                # The byte count drives ``slskd_progress_at``: if these bytes
                # differ from the last observation the marker is refreshed, and
                # if they do not it is left to age. That is what makes a
                # frozen transfer detectable at all — ``updated_at`` cannot
                # distinguish "bytes moved" from "row touched".
                bytes_seen=transfer.get("bytesTransferred"),
            )
        except Exception:
            pass


# =============================================================================
# TRANSFER STATE RECONCILIATION
# =============================================================================

def _reconcile_stale_moving(stale_minutes: int = 10) -> dict[str, int]:
    stats = {"imported": 0, "reset": 0, "skipped": 0}

    try:
        from db.repositories.queue import update_queue_item
        from services.downloads.download_organize_helpers import _build_target_path
    except Exception:
        return stats

    try:
        with db_session() as session:
            rows = session.execute(text("""
                SELECT * FROM download_queue
                WHERE status = 'moving'
                  AND updated_at < CURRENT_TIMESTAMP - make_interval(mins => :stale_minutes)
            """), {"stale_minutes": stale_minutes}).fetchall() or []
            items = [dict(r._mapping) for r in rows]
    except Exception as exc:
        logger.error("Could not fetch stale 'moving' items", error=str(exc))
        return stats

    for item in items:
        queue_id = item.get("id")
        try:
            target = item.get("music_file_path")
            if not (target and os.path.isfile(str(target))):
                try:
                    target = _build_target_path(
                        _MUSIC_ROOT,
                        item.get("album_artist") or item.get("artist"),
                        item.get("year"),
                        item.get("album"),
                        item.get("artist"),
                        item.get("title"),
                        item.get("track_number"),
                        item.get("file_path") or "track.mp3",
                        disc_number=item.get("disc_number"),
                    )
                except Exception:
                    target = None

            if target and os.path.isfile(str(target)):
                update_queue_item(
                    queue_id,
                    status="imported",
                    music_file_path=str(target),
                    file_path=str(target),
                    found_filename=os.path.basename(str(target)),
                    copied_individually=1,
                    copied_individually_at=datetime.now().isoformat(),
                )
                stats["imported"] += 1
            else:
                update_queue_item(queue_id, status="downloading")
                stats["reset"] += 1
        except Exception:
            stats["skipped"] += 1

    return stats


def _reconcile_transfer_state(
    item: dict[str, Any],
    slskd: Any,
    active: list[dict[str, Any]] | None = None,
    now: datetime | None = None,
    *,
    fs_files: list[dict[str, Any]] | None = None,
    fs_index: dict[str, Any] | None = None,
) -> bool | str:
    queue_id = item.get("id")
    found_fn = (item.get("found_filename") or "").strip()

    if active is None:
        try:
            active = slskd.get_active_downloads()
        except Exception:
            active = []

    if not active:
        if _is_stale_queue_item(item, stale_minutes=10, now=now):
            from db.repositories.queue import mark_failed
            mark_failed(queue_id, "Transfer missing from slskd API while marked downloading")
            return True
        return False

    transfer = None
    found_norm = _normalize_transfer_key(found_fn)
    for t in active:
        filename = _normalize_transfer_key(t.get("filename") or "")
        if found_norm and filename and (
            filename == found_norm or os.path.basename(filename) == os.path.basename(found_norm)
        ):
            transfer = t
            break

    if transfer is None:
        if _is_stale_queue_item(item, stale_minutes=10, now=now):
            from db.repositories.queue import mark_failed
            mark_failed(queue_id, "Transfer missing from slskd API while marked downloading")
            return True
        return False

    state = slskd.state_text(transfer.get("state"))
    failed_states = slskd.FAILED_STATES

    if state in failed_states:
        _remember_failed_peer(transfer, queue_id, reason=str(state))
        from db.repositories.queue import mark_failed
        mark_failed(queue_id, f"slskd transfer failed: {state}")
        return True

    if slskd.is_success_state(state):
        local = str(transfer.get("localFilePath") or "")
        landed = _wait_for_transfer_file(
            found_fn, local, fs_files=fs_files, fs_index=fs_index
        )
        if landed:
            _clear_cycle_counter(_SUCCEEDED_NOT_FOUND_CYCLES, queue_id)
            return landed

        _succeeded_not_found_cycles = _bump_cycle_counter(
            _SUCCEEDED_NOT_FOUND_CYCLES, queue_id
        )
        _grace_exhausted = (
            _succeeded_not_found_cycles >= _SLSKD_SUCCEEDED_NOT_FOUND_MAX_CYCLES
            or _is_stale_queue_item(item, stale_minutes=_SLSKD_SUCCEEDED_NOT_FOUND_TIMEOUT_MINUTES, now=now)
        )
        if _grace_exhausted:
            _clear_cycle_counter(_SUCCEEDED_NOT_FOUND_CYCLES, queue_id)
            _remember_failed_peer(transfer, queue_id, reason=str(state))
            try:
                transfer_id = str(transfer.get("id") or "")
                username = str(transfer.get("username") or "")
                if transfer_id and username:
                    slskd.cancel_download(username, transfer_id, remove=True)
            except Exception:
                pass

            from db.repositories.queue import mark_failed
            mark_failed(queue_id, "slskd transfer succeeded but local file not found")
            return True
        return False

    if state == slskd.STATE_QUEUED_REMOTELY:
        if _is_stale_queue_item(item, stale_minutes=_SLSKD_REMOTELY_QUEUED_TIMEOUT_MINUTES, now=now):
            try:
                transfer_id = str(transfer.get("id") or "")
                username = str(transfer.get("username") or "")
                if transfer_id and username:
                    slskd.cancel_download(username, transfer_id, remove=True)
            except Exception:
                pass
            _remember_failed_peer(transfer, queue_id, reason=str(state))
            from db.repositories.queue import mark_failed
            mark_failed(queue_id, "Remotely queued too long")
            return True
        return False

    if state in slskd.ACTIVE_STATES:
        if _is_stale_queue_item(item, stale_minutes=_SLSKD_ACTIVE_STATE_TIMEOUT_MINUTES, now=now):
            try:
                transfer_id = str(transfer.get("id") or "")
                username = str(transfer.get("username") or "")
                if transfer_id and username:
                    slskd.cancel_download(username, transfer_id, remove=True)
            except Exception:
                pass
            _remember_failed_peer(transfer, queue_id, reason=str(state))
            from db.repositories.queue import mark_failed
            mark_failed(queue_id, f"slskd download timed out ({state})")
            return True

    return False


# =============================================================================
# MODULAR HELPERS FOR check_completed_downloads (ISSUE #6)
# =============================================================================

def _basename_lookup_index(fs_files: list[dict[str, Any]]) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """(exact, punctuation-stripped, track-prefix-stripped) basename -> path.

    Built ONCE per completion pass. The old ``_collect_slskd_completed_map``
    walked every download root once PER completed transfer, which is O(transfers
    x files); on a large downloads tree with a long transfer history that alone
    blew the 120 s maintenance budget.
    """
    exact: dict[str, str] = {}
    punct: dict[str, str] = {}
    prefix: dict[str, str] = {}
    for f in fs_files or []:
        full = str(f.get("full_path") or "")
        if not full:
            continue
        base = os.path.basename(full)
        if not base:
            continue
        exact.setdefault(_ud.normalize("NFC", base).lower(), full)
        _punct = _punctuation_stripped_key(base)
        if _punct:
            punct.setdefault(_punct, full)
        _pfx = _track_prefix_stripped_key(base)
        if _pfx:
            prefix.setdefault(_pfx, full)
    return exact, punct, prefix


def _collect_slskd_completed_map(
    slskd: Any,
    downloads_dir: str,
    fs_files: list[dict[str, Any]] | None = None,
    *,
    transfers: list[dict[str, Any]] | None = None,
) -> dict[str, str]:
    """Build a lookup map of normalized remote/local keys -> resolved on-disk path.

    ``transfers`` lets the completion pass reuse its single active-download
    snapshot instead of requesting ``transfers/downloads`` a second time.
    """
    slskd_completed: dict[str, str] = {}
    if slskd is None:
        return slskd_completed

    if fs_files is None:
        fs_files = _scan_download_filesystem(downloads_dir)
    exact_index, punct_index, prefix_index = _basename_lookup_index(fs_files)

    try:
        completed = transfers if transfers is not None else slskd.get_completed_transfers()
        for transfer in completed:
            local = str(transfer.get("localFilePath") or "").replace("\\", "/").strip()
            remote = str(transfer.get("filename") or "").replace("\\", "/").strip()
            remote_norm = _normalize_transfer_key(remote)
            resolved_local = local

            if (not resolved_local or not os.path.isfile(resolved_local)) and downloads_dir and remote_norm:
                _candidate = os.path.join(downloads_dir, remote)
                if os.path.isfile(_candidate):
                    resolved_local = _candidate
                else:
                    _cand_base = os.path.basename(remote_norm)
                    if _cand_base:
                        _base_key = _ud.normalize("NFC", _cand_base).lower()
                        _base_punct = _punctuation_stripped_key(_cand_base)
                        _base_pfx = _track_prefix_stripped_key(_cand_base)
                        resolved_local = (
                            exact_index.get(_base_key)
                            or (punct_index.get(_base_punct) if _base_punct else None)
                            or (prefix_index.get(_base_pfx) if _base_pfx else None)
                            or ""
                        )

            if resolved_local and os.path.isfile(resolved_local):
                if remote_norm:
                    slskd_completed[remote_norm] = resolved_local
                    slskd_completed[os.path.basename(remote_norm)] = resolved_local
                slskd_completed[os.path.basename(resolved_local).lower()] = resolved_local
    except Exception:
        pass

    return slskd_completed


def _scan_download_filesystem(downloads_dir: str) -> list[dict[str, Any]]:
    """Walk all download/torrent directories and return discovered audio file records."""
    fs_files: list[dict[str, Any]] = []
    if not downloads_dir or not os.path.isdir(downloads_dir):
        return fs_files

    try:
        from services.infrastructure.filesystem_service import (
            _original_archive_subfolder_name,
            resolve_original_archive_dir,
        )
        _archive_dir = resolve_original_archive_dir()
        _archive_name = _original_archive_subfolder_name()
        _walk_roots = _resolve_walk_roots(downloads_dir)

        seen_paths: set[str] = set()
        for _walk_root in _walk_roots:
            for root, dirs, files in os.walk(_walk_root):
                dirs[:] = [
                    d for d in dirs
                    if d != _archive_name
                    and os.path.normpath(os.path.join(root, d)) != _archive_dir
                    and not d.startswith(".")
                    and not d.startswith("__")
                    and d.lower() != "original"
                ]
                for filename in sorted(files):
                    ext = os.path.splitext(filename)[1].lower()
                    if ext not in _AUDIO_EXTENSIONS:
                        continue
                    full_path = os.path.join(root, filename)
                    if full_path in seen_paths:
                        continue
                    seen_paths.add(full_path)
                    fs_files.append({
                        "full_path": full_path,
                        "rel_path": os.path.relpath(full_path, downloads_dir),
                    })
    except Exception:
        pass

    return fs_files


def _load_claimed_files() -> set[str]:
    """Load filenames already claimed by imported/moving queue items."""
    claimed_files: set[str] = set()
    try:
        with db_session() as session:
            rows = session.execute(text("""
                SELECT found_filename FROM download_queue
                WHERE found_filename IS NOT NULL
                  AND found_filename <> ''
                  AND status NOT IN ('downloading', 'queued', 'failed', 'searching')
            """)).fetchall() or []
        for row in rows:
            fn = (row[0] or "") if not hasattr(row, "_mapping") else (row._mapping.get("found_filename") or "")
            if fn:
                norm = _normalize_transfer_key(fn)
                if norm:
                    claimed_files.add(norm)
                    claimed_files.add(os.path.basename(norm))
    except Exception:
        pass
    return claimed_files


def _try_match_slskd_completed(
    item: dict[str, Any],
    found_fn: str,
    slskd_completed: dict[str, str],
    claimed_files: set[str],
    downloads_dir: str,
) -> tuple[str, str | None, str | None, str]:
    """Stage 1: Match against slskd's completed transfers API.

    Returns ``(status, match_found, abs_path, match_source)`` where status is
    ``'matched'``, ``'failed'``, or ``'none'``.
    """
    if not found_fn:
        return "none", None, None, ""

    found_norm = _normalize_transfer_key(found_fn)
    abs_path = (
        slskd_completed.get(found_norm)
        or slskd_completed.get(os.path.basename(found_norm))
    ) if found_norm else None

    if not abs_path:
        return "none", None, None, ""

    abs_path = str(abs_path).replace("\\", "/")
    if not os.path.isfile(abs_path) or _is_file_claimed(abs_path, claimed_files, downloads_dir):
        return "none", None, None, ""

    try:
        _artist_ok = _file_artist_matches_queue_item(abs_path, item)
    except Exception:
        _artist_ok = None

    if _artist_ok is False:
        return "none", None, None, ""

    queue_id = item.get("id")
    _discard_detail: dict[str, Any] = {}
    is_match, match_source = _file_matches_queue_item(abs_path, item, detail=_discard_detail)
    if is_match:
        match_found = os.path.relpath(abs_path, downloads_dir)
        _claim_file(abs_path, claimed_files, downloads_dir)
        return "matched", match_found, abs_path, match_source

    from db.repositories.queue import mark_failed
    # The exact expected/observed evidence, not a bare "rejected (metadata)".
    _delete_mismatched_download(
        abs_path,
        queue_id,
        _discard_detail_sentence(_discard_detail, match_source),
    )
    _block_peer_for_queue_item(queue_id, found_fn)
    _record_discarded_download(
        item=item,
        queue_id=queue_id,
        detail=_discard_detail,
        match_source=match_source,
        filename=found_fn,
    )
    mark_failed(queue_id, _queue_reject_failure_reason(match_source))
    return "failed", None, None, match_source


def _try_match_exact_candidates(
    item: dict[str, Any],
    found_fn: str,
    fs_index: dict[str, Any],
    claimed_files: set[str],
    downloads_dir: str,
) -> tuple[str, str | None, str | None, str]:
    """Stages 2 & 3: Exact relative path, basename, or stripped-basename match.

    Note: Preserves original fallback behavior where a rejected exact filename
    marks the item failed and still allows the caller to fall through to fuzzy
    matching if needed, or returns ``'matched'`` on success.
    """
    if not found_fn:
        return "none", None, None, ""

    found_norm = _normalize_transfer_key(found_fn)
    found_basename = os.path.basename(found_norm) if found_norm else None
    exact_candidates: list[dict[str, Any]] = []

    if found_norm:
        hit = fs_index["by_rel_norm"].get(found_norm)
        if hit:
            exact_candidates.append(hit)
    if found_basename:
        exact_candidates.extend(fs_index["by_basename"].get(found_basename.lower(), []))
        _stripped = _accent_stripped_key(found_basename)
        if _stripped and _stripped != found_basename.lower():
            exact_candidates.extend(fs_index["by_basename"].get(_stripped, []))
        _punct = _punctuation_stripped_key(found_basename)
        if _punct:
            exact_candidates.extend(fs_index["by_punct"].get(_punct, []))

    queue_id = item.get("id")
    seen_paths: set[str] = set()
    for f in exact_candidates:
        candidate = f["full_path"]
        if candidate in seen_paths:
            continue
        seen_paths.add(candidate)
        rel = f["rel_path"].replace("\\", "/")
        if _is_file_claimed(candidate, claimed_files, downloads_dir):
            continue
        try:
            _artist_ok = _file_artist_matches_queue_item(candidate, item)
        except Exception:
            _artist_ok = None
        if _artist_ok is False:
            continue

        _discard_detail: dict[str, Any] = {}
        is_match, match_source = _file_matches_queue_item(
            candidate, item, rel, detail=_discard_detail
        )
        if not is_match:
            from db.repositories.queue import mark_failed
            _delete_mismatched_download(
                candidate,
                queue_id,
                "exact filename match — "
                + _discard_detail_sentence(_discard_detail, match_source),
            )
            _block_peer_for_queue_item(queue_id, found_fn)
            _record_discarded_download(
                item=item,
                queue_id=queue_id,
                detail=_discard_detail,
                match_source=match_source,
                filename=rel,
            )
            mark_failed(queue_id, _queue_reject_failure_reason(match_source))
            return "rejected_exact", None, None, match_source

        _claim_file(candidate, claimed_files, downloads_dir)
        return "matched", f["rel_path"], candidate, match_source

    return "none", None, None, ""


def _ranked_fuzzy_candidates(
    item: dict[str, Any],
    found_fn: str,
    candidates: list[dict[str, Any]],
    *,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Order fuzzy candidates by a CHEAP filename score and cap the tag reads.

    ``_fuzzy_candidates`` matches on ANY shared token, so a large downloads tree
    yields hundreds of mostly unrelated files. Each candidate then paid a
    ``read_mp3_metadata`` (a network round-trip on a NAS when cold) — the
    63 s ``items_ms`` for a single queue row. The filename score is pure string
    work, so rank by it first and only read tags for the top N. A candidate
    whose basename is the exact slskd filename always comes first: its verdict
    is what decides whether a mismatched download is deleted and rescheduled.
    """
    limit = _FUZZY_METADATA_CANDIDATE_LIMIT if limit is None else int(limit)
    expected_bases: set[str] = set()
    if found_fn:
        base = os.path.basename(str(found_fn).replace("\\", "/"))
        if base:
            expected_bases.add(base.lower())
            expected_bases.add(base)

    def _is_expected(candidate: dict[str, Any]) -> bool:
        base = os.path.basename(str(candidate.get("full_path") or ""))
        return base.lower() in expected_bases or base in expected_bases

    def _name_score(candidate: dict[str, Any]) -> float:
        try:
            from services.queue.queue_scoring import _score_soulseek_candidate

            rel = str(candidate.get("rel_path") or "").replace("\\", "/")
            return float(_score_soulseek_candidate(rel, item))
        except Exception:
            return 0.0

    expected = [c for c in candidates if _is_expected(c)]
    others = sorted(
        (c for c in candidates if not _is_expected(c)),
        key=_name_score,
        reverse=True,
    )
    if limit > 0:
        others = others[:limit]
    return expected + others


def _try_match_fuzzy_candidates(
    item: dict[str, Any],
    found_fn: str,
    fs_index: dict[str, Any],
    fs_files: list[dict[str, Any]],
    claimed_files: set[str],
) -> tuple[str, str | None, str | None, str]:
    """Stage 4: Fuzzy token/punctuation candidate scoring and metadata verification."""
    queue_id = item.get("id")
    _expected_bases: set[str] = set()
    if found_fn:
        _fb = os.path.basename(found_fn)
        if _fb:
            _expected_bases.add(_fb.lower())
            _expected_bases.add(_fb)

    from db.repositories.queue import mark_failed

    for f in _ranked_fuzzy_candidates(
        item, found_fn, _fuzzy_candidates(fs_index, item, fs_files)
    ):
        rel = f["rel_path"].replace("\\", "/")
        fn_key = _normalize_transfer_key(rel)
        if fn_key in claimed_files or os.path.basename(fn_key) in claimed_files:
            continue
        candidate = f["full_path"]
        _cand_base = os.path.basename(candidate)
        _is_expected_base = _cand_base.lower() in _expected_bases or _cand_base in _expected_bases

        _meta_detail: dict[str, Any] = {}
        try:
            from services.queue.queue_metadata_matcher import _metadata_matches_queue_item
            meta_state = _metadata_matches_queue_item(
                candidate, item, detail=_meta_detail
            )
        except Exception:
            meta_state = None

        if meta_state is False:
            if _is_expected_base:
                # Name the expected and observed values, so "(Dust)" can be
                # verified instead of guessed at from a bare "metadata mismatch".
                _meta_reason = _discard_detail_sentence(_meta_detail, "metadata")
                _delete_mismatched_download(
                    candidate,
                    queue_id,
                    _meta_reason or "metadata mismatch",
                )
                _record_discarded_download(
                    item=item,
                    queue_id=queue_id,
                    detail=_meta_detail,
                    match_source="metadata",
                    filename=fn_key,
                )
                _block_peer_for_queue_item(queue_id, found_fn)
                mark_failed(
                    queue_id,
                    _meta_reason
                    or "Downloaded file did not match queue item; deleted and rescheduled",
                )
                return "failed", None, None, ""
            continue

        if meta_state is None:
            try:
                from services.queue.queue_scoring import _score_soulseek_candidate
                score = _score_soulseek_candidate(
                    rel, item, candidate_duration=_extract_duration_seconds(candidate)
                )
            except Exception:
                score = 0.0
            if score < _SLSKD_MIN_ACCEPT_SCORE:
                if _is_expected_base:
                    _delete_mismatched_download(candidate, queue_id, f"below accept threshold (score={score:.2f})")
                    _block_peer_for_queue_item(queue_id, found_fn)
                    mark_failed(queue_id, "Downloaded file below acceptance threshold; deleted and rescheduled")
                    return "failed", None, None, ""
                continue

        try:
            _artist_ok = _file_artist_matches_queue_item(candidate, item)
        except Exception:
            _artist_ok = None

        if _artist_ok is False:
            if _is_expected_base:
                _delete_mismatched_download(candidate, queue_id, "artist mismatch")
                _block_peer_for_queue_item(queue_id, found_fn)
                mark_failed(queue_id, "Downloaded file artist did not match queue item; deleted and rescheduled")
                return "failed", None, None, ""
            continue

        if meta_state is None and _artist_ok is not True:
            continue

        match_source = "metadata" if meta_state is True else "filename"
        claimed_files.add(fn_key)
        claimed_files.add(os.path.basename(fn_key))
        return "matched", rel, candidate, match_source

    return "none", None, None, ""


def _try_reconcile_active_slskd(
    item: dict[str, Any],
    found_fn: str,
    slskd: Any,
    active_transfers: list[dict[str, Any]],
    claimed_files: set[str],
    downloads_dir: str,
    db_now: datetime,
    *,
    fs_files: list[dict[str, Any]] | None = None,
    fs_index: dict[str, Any] | None = None,
) -> tuple[str, str | None, str | None, str]:
    """Reconcile against active slskd transfers when no local file matched initially."""
    if slskd is None:
        return "none", None, None, ""

    queue_id = item.get("id")
    from db.repositories.queue import mark_failed

    _reconciled = _reconcile_transfer_state(
        item,
        slskd,
        active=active_transfers,
        now=db_now,
        fs_files=fs_files,
        fs_index=fs_index,
    )
    if _reconciled is True:
        return "failed", None, None, ""

    if isinstance(_reconciled, str) and _reconciled:
        _landed_path = _reconciled
        if os.path.isfile(_landed_path) and not _is_file_claimed(_landed_path, claimed_files, downloads_dir):
            try:
                _artist_ok = _file_artist_matches_queue_item(_landed_path, item)
            except Exception:
                _artist_ok = None
            if _artist_ok is not False:
                is_match, match_source = _file_matches_queue_item(_landed_path, item, None)
                if is_match:
                    match_found = (
                        os.path.relpath(_landed_path, downloads_dir)
                        if downloads_dir
                        else _landed_path
                    )
                    _claim_file(_landed_path, claimed_files, downloads_dir)
                    return "matched", match_found, _landed_path, match_source

                _delete_mismatched_download(_landed_path, queue_id, f"landed file mismatch ({match_source})")
                _block_peer_for_queue_item(queue_id, found_fn)
                mark_failed(queue_id, "Downloaded file did not match queue item; deleted and rescheduled")
                return "failed", None, None, match_source

            _delete_mismatched_download(_landed_path, queue_id, "landed file artist mismatch")
            _block_peer_for_queue_item(queue_id, found_fn)
            mark_failed(queue_id, "Downloaded file artist did not match queue item; deleted and rescheduled")
            return "failed", None, None, ""

        _landed_cycles = _bump_cycle_counter(_LANDED_NOT_IMPORTED_CYCLES, queue_id)
        if _landed_cycles >= _LANDED_NOT_IMPORTED_MAX_CYCLES:
            _clear_cycle_counter(_LANDED_NOT_IMPORTED_CYCLES, queue_id)
            mark_failed(queue_id, "Slskd file landed but could not be claimed/imported")
            return "failed", None, None, ""

    return "none", None, None, ""


def _process_single_downloading_item(
    item: dict[str, Any],
    *,
    slskd: Any,
    slskd_completed: dict[str, str],
    active_transfers: list[dict[str, Any]],
    fs_files: list[dict[str, Any]],
    fs_index: dict[str, Any],
    claimed_files: set[str],
    downloads_dir: str,
    db_now: datetime,
    stats: dict[str, Any],
) -> None:
    """Process a single queue item in 'downloading' state and update ``stats``."""
    from db.repositories.queue import mark_failed, update_queue_item

    queue_id = item.get("id")
    fresh = _refresh_downloading_item(queue_id)
    if fresh is None:
        stats["skipped"] += 1
        return
    item = fresh

    _item_source = str(item.get("source") or "").lower()
    if _item_source in ("local", "discovered"):
        stats["skipped"] += 1
        return

    existing_music = item.get("music_file_path")
    if existing_music and os.path.isfile(existing_music):
        update_queue_item(
            queue_id,
            status="imported",
            copied_individually=1,
            copied_individually_at=datetime.now().isoformat(),
        )
        stats["imported"] += 1
        return

    found_fn = (item.get("found_filename") or "").replace("\\", "/").strip()
    match_found: str | None = None
    abs_path: str | None = None
    match_source = ""

    # 1. slskd completed-transfers lookup
    status, match_found, abs_path, match_source = _try_match_slskd_completed(
        item, found_fn, slskd_completed, claimed_files, downloads_dir
    )
    if status == "failed":
        stats["failed"] += 1
        return

    # 2 & 3. Exact path / basename / stripped-basename lookup
    if match_found is None:
        status, match_found, abs_path, match_source = _try_match_exact_candidates(
            item, found_fn, fs_index, claimed_files, downloads_dir
        )
        if status == "rejected_exact":
            stats["failed"] += 1

    # 4. Fuzzy candidate lookup
    if match_found is None:
        status, match_found, abs_path, match_source = _try_match_fuzzy_candidates(
            item, found_fn, fs_index, fs_files, claimed_files
        )
        if status == "failed":
            stats["failed"] += 1
            return

    # 5. Reconcile active slskd transfers or stale items if still unmatched
    if match_found is None or abs_path is None:
        status, match_found, abs_path, match_source = _try_reconcile_active_slskd(
            item,
            found_fn,
            slskd,
            active_transfers,
            claimed_files,
            downloads_dir,
            db_now,
            fs_files=fs_files,
            fs_index=fs_index,
        )
        if status == "failed":
            stats["failed"] += 1
            return

        if abs_path is None or match_found is None:
            if _is_stale_queue_item(item, stale_minutes=_STALE_DOWNLOADING_MINUTES, now=db_now):
                if _matching_file_exists_unconfirmed(item, fs_files, downloads_dir):
                    stats["skipped"] += 1
                    return
                mark_failed(queue_id, "No file found while marked downloading")
                stats["failed"] += 1
                return
            stats["skipped"] += 1
            return

    # 6. Pre-copy duration verification
    expected_dur = item.get("duration")
    if expected_dur:
        expected_dur = queue_duration_seconds(expected_dur)
    if expected_dur:
        actual_dur = _extract_duration_seconds(abs_path)
        if actual_dur and abs(expected_dur - actual_dur) > _length_tolerance_for_file(abs_path, item):
            _delete_mismatched_download(
                abs_path, queue_id, f"duration mismatch: expected {expected_dur}s, got {actual_dur}s"
            )
            _block_peer_for_queue_item(queue_id, found_fn)
            mark_failed(queue_id, f"Pre-copy duration mismatch: expected {expected_dur}s, got {actual_dur}s")
            stats["failed"] += 1
            return

    # 7. Move to library and import
    try:
        update_queue_item(queue_id, found_filename=match_found, file_path=abs_path)
    except Exception:
        pass

    move_result = _move_and_import(item, abs_path, match_source)
    if move_result.get("success"):
        stats["imported"] += 1
    else:
        stats["errors"] += 1


# =============================================================================
# MAIN ENTRYPOINT
# =============================================================================

def check_completed_downloads() -> dict[str, Any]:
    """Reconcile ``downloading`` queue rows against slskd and the filesystem.

    ⚠️ STAGE TIMINGS are recorded in ``stats["timings_ms"]`` and logged at INFO
    when the pass takes >= 5 s. The 120 s maintenance timeout used to fire with
    no indication of which stage was responsible; the two pathological ones were
    ``_collect_slskd_completed_map`` (walked every download root once PER
    completed transfer) and ``_wait_for_transfer_file`` (walked every root
    before checking the O(1) candidate paths). Both are now bounded.
    """
    import time as _time

    started = _time.monotonic()
    timings: dict[str, float] = {}
    stats: dict[str, Any] = {
        "success": True,
        "downloading_items": 0,
        "imported": 0,
        "failed": 0,
        "skipped": 0,
        "errors": 0,
        "deferred": 0,
    }

    def _mark(name: str, since: float) -> None:
        timings[f"{name}_ms"] = round((_time.monotonic() - since) * 1000.0, 1)

    def _finalize() -> dict[str, Any]:
        timings["total_ms"] = round((_time.monotonic() - started) * 1000.0, 1)
        stats["timings_ms"] = timings

        # ⚠️ 3,404 OF 12,406 LOG LINES over four days were this one stage-timing
        # record — a maintenance hook that runs every cycle was writing at INFO
        # whether or not anything was slow, which is what buried the real signals.
        #
        # It is now DEBUG in the normal case and a WARNING only when the pass is
        # genuinely slow, so the breakdown is still there exactly when it is
        # being looked for (and `grep` on a slow pass still finds it).
        if timings["total_ms"] >= _SLOW_PASS_WARNING_MS:
            logger.warning(
                "check_completed_downloads was slow",
                **stats["timings_ms"],
                downloading_items=stats.get("downloading_items", 0),
                deferred=stats.get("deferred", 0),
            )
        else:
            logger.debug(
                "check_completed_downloads stage timings",
                **stats["timings_ms"],
                downloading_items=stats.get("downloading_items", 0),
            )
        return stats

    t = _time.monotonic()
    try:
        moving_stats = _reconcile_stale_moving()
        stats["imported"] += moving_stats.get("imported", 0)
    except Exception:
        pass
    _mark("reconcile_moving", t)

    t = _time.monotonic()
    db_now = _db_now_naive()
    _mark("db_now", t)

    try:
        from db.repositories.queue import get_queue_status_counts
        t = _time.monotonic()
        downloading_count = get_queue_status_counts().get("downloading", 0)
        _mark("queue_counts", t)
        if not downloading_count:
            return _finalize()
        stats["downloading_items"] = downloading_count
    except Exception:
        pass

    try:
        from api_clients.slskd_http import get_slskd_client
        from services.downloads.download_scan_service import resolve_downloads_dir
        from services.downloads.slskd_service import SlskdService

        # ── Rows first: every later stage is per-downloading-row work ─────
        t = _time.monotonic()
        try:
            with db_session() as session:
                rows = session.execute(
                    text("SELECT * FROM download_queue WHERE status = 'downloading' ORDER BY id")
                ).fetchall() or []
                downloading = [dict(r._mapping) for r in rows]
        except Exception:
            stats["errors"] += 1
            return _finalize()
        _mark("queue_rows", t)

        if not downloading:
            return _finalize()

        slskd_client = get_slskd_client()
        slskd = SlskdService(http_client=slskd_client) if slskd_client is not None else None
        downloads_dir = resolve_downloads_dir()

        # ── ONE slskd transfers call per pass, THEN sync progress ────────
        # ``get_completed_transfers`` is just a filtered view of the same
        # ``transfers/downloads`` response. Calling both (plus the reaper)
        # made one pass pay that slow endpoint's latency 2-3 times, and the
        # progress marker was only refreshed after the filesystem walk — so a
        # timed-out pass left every live transfer looking "no byte progress for
        # 20m" and ``cleanup_stuck_items`` reset them mid-download. Progress
        # now lands before any expensive stage, and the completed map reuses
        # this exact snapshot.
        t = _time.monotonic()
        active_transfers: list[dict[str, Any]] = []
        if slskd is not None:
            _transfer_timeout = max(
                5.0, float(_COMPLETION_PASS_BUDGET_SECONDS or 60.0) / 2.0
            )
            try:
                try:
                    active_transfers = slskd.get_active_downloads(
                        timeout=_transfer_timeout
                    )
                except TypeError:
                    active_transfers = slskd.get_active_downloads()
            except Exception:
                active_transfers = []
            if active_transfers:
                _sync_download_progress(active_transfers, downloading)
        _mark("active_transfers", t)

        # ⚠️ ONE filesystem walk per pass, then index it. The completed-transfer
        # map used to walk the tree again for every transfer.
        t = _time.monotonic()
        fs_files = _scan_download_filesystem(downloads_dir)
        _mark("fs_scan", t)

        t = _time.monotonic()
        fs_index = _build_download_index(fs_files) if fs_files else {
            "by_rel_norm": {},
            "by_basename": {},
            "by_punct": {},
            "by_prefix": {},
            "by_token": {},
        }
        _mark("fs_index", t)

        t = _time.monotonic()
        completed_transfers: list[dict[str, Any]] = []
        if slskd is not None and active_transfers:
            try:
                completed_transfers = [
                    transfer
                    for transfer in active_transfers
                    if slskd.is_success_state(transfer.get("state"))
                ]
            except Exception:
                completed_transfers = []
        slskd_completed = _collect_slskd_completed_map(
            slskd,
            downloads_dir,
            fs_files,
            transfers=completed_transfers,
        )
        _mark("slskd_completed_map", t)

        t = _time.monotonic()
        claimed_files = _load_claimed_files()
        _mark("claimed_files", t)

        present_ids: set[int] = set()
        for _row in downloading:
            try:
                present_ids.add(int(_row.get("id")))
            except (TypeError, ValueError):
                continue
        for _stale_id in list(_LAST_COMPLETION_CHECKED_AT):
            if _stale_id not in present_ids:
                _LAST_COMPLETION_CHECKED_AT.pop(_stale_id, None)

        def _check_order(item: dict[str, Any]) -> tuple[float, int]:
            try:
                _qid = int(item.get("id"))
            except (TypeError, ValueError):
                return (0.0, 0)
            return (_LAST_COMPLETION_CHECKED_AT.get(_qid, 0.0), _qid)

        downloading.sort(key=_check_order)

        t = _time.monotonic()
        for index, item in enumerate(downloading):
            if (
                _COMPLETION_PASS_BUDGET_SECONDS > 0
                and index > 0
                and (_time.monotonic() - started) >= _COMPLETION_PASS_BUDGET_SECONDS
            ):
                stats["deferred"] = len(downloading) - index
                logger.info(
                    "Completion pass reached time budget — deferring remaining downloads",
                    processed=index,
                    deferred=stats["deferred"],
                    budget_seconds=_COMPLETION_PASS_BUDGET_SECONDS,
                )
                break
            try:
                _LAST_COMPLETION_CHECKED_AT[int(item.get("id"))] = _time.monotonic()
            except (TypeError, ValueError):
                pass
            try:
                _process_single_downloading_item(
                    item,
                    slskd=slskd,
                    slskd_completed=slskd_completed,
                    active_transfers=active_transfers,
                    fs_files=fs_files,
                    fs_index=fs_index,
                    claimed_files=claimed_files,
                    downloads_dir=downloads_dir,
                    db_now=db_now,
                    stats=stats,
                )
            except Exception:
                stats["errors"] += 1
        _mark("items", t)

        return _finalize()

    except Exception as exc:
        logger.error("check_completed_downloads failed", error=str(exc))
        stats["success"] = False
        stats["error"] = str(exc)
        return _finalize()

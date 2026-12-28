"""Central playlist publish verification and reverse-membership updates.

A successful Navidrome API response is not proof of stored membership. This
module is the single place that compares requested vs stored IDs, classifies
SUCCESS/PARTIAL/FAILED, resolves stale IDs once, and records only VERIFIED
stored membership into the reverse playlist index.
"""

from __future__ import annotations

import logging
from typing import Any, Iterable

from services.playlists.playlist_integration import (
    membership_status,
    playlist_input_hash,
)

logger = logging.getLogger(__name__)


def build_input_hash(
    playlist_name: str,
    requested_ids: list[str],
    rows: list[dict[str, Any]] | None = None,
    *,
    config_version: str = "1",
    max_tracks: int | None = None,
    max_per_artist: int | None = None,
) -> str:
    """Hash canonical inputs; IDs alone are a valid, stable fallback."""
    rows = rows or [{"id": track_id} for track_id in requested_ids]
    return playlist_input_hash(
        playlist_name,
        rows,
        config_version=config_version,
        max_tracks=max_tracks,
        max_per_artist=max_per_artist,
    )


#: The playlist was written, but its contents could not be READ BACK.
#:
#: ⚠️ NOT the same as FAILED. ``read_stored_membership`` returns None when the
#: server could not be reached — a Navidrome ``getPlaylist`` read timeout, which
#: this library hits routinely during a rescan (see the unified log's
#: "Navidrome getPlaylist failed after 1 attempts ... ReadTimeout"). The old code
#: collapsed that into FAILED with ``stored_count=0``, so every playlist in the
#: run reported "requested=300 stored=0 missing=300" — a terrifying message for
#: a write that very likely succeeded — and ``record_verified_membership``
#: refused to store the reverse membership for ANY of them.
STATUS_UNVERIFIED = "UNVERIFIED"


def verify_membership(
    requested_ids: Iterable[str],
    stored_ids: Iterable[str] | None,
    *,
    unresolved_ids: Iterable[str] | None = None,
    publish_failed: bool = False,
) -> dict[str, Any]:
    """Compare requested and actually stored IDs (SPEC §12/§2)."""
    requested = [str(v) for v in (requested_ids or []) if str(v or "").strip()]
    unresolved = [
        str(v) for v in (unresolved_ids or []) if str(v or "").strip()
    ]
    if publish_failed:
        # The WRITE itself failed — that is a real failure, and reporting every
        # requested id as missing is accurate.
        return {
            "requested_ids": requested,
            "stored_ids": [],
            "missing_ids": requested,
            "unexpected_ids": [],
            "unresolved_ids": unresolved,
            "requested_count": len(requested),
            "stored_count": 0,
            "status": "FAILED",
            "readback": False,
        }
    if stored_ids is None:
        # ⚠️ THE WRITE WAS NOT VERIFIED — that is NOT the same as "it stored
        # nothing". Treating the two alike produced a wall of
        # "requested=300 stored=0 missing=300 FAILED" for playlists that were
        # written fine and merely could not be read back after a Navidrome
        # timeout. ``missing_ids`` is left EMPTY on purpose: we do not know.
        return {
            "requested_ids": requested,
            "stored_ids": [],
            "missing_ids": [],
            "unexpected_ids": [],
            "unresolved_ids": unresolved,
            "requested_count": len(requested),
            "stored_count": 0,
            "status": STATUS_UNVERIFIED,
            "readback": False,
        }
    stored = [str(v) for v in stored_ids]
    comparison = membership_status(requested, stored)
    missing = comparison["unresolved_ids"]
    # A requested ID filtered as unresolved never reached storage.
    for track_id in unresolved:
        if track_id not in missing:
            missing.append(track_id)
    status = "SUCCESS" if requested == stored and not unresolved else "PARTIAL"
    return {
        "requested_ids": requested,
        "stored_ids": stored,
        "missing_ids": missing,
        "unexpected_ids": comparison["extra_ids"],
        "unresolved_ids": unresolved,
        "requested_count": len(requested),
        "stored_count": len(stored),
        "status": status,
        "readback": True,
    }


def read_stored_membership(
    clients: list[Any],
    playlist_name: str,
    *,
    playlist_id: str | None = None,
) -> list[str] | None:
    """Read the playlist's actual ordered IDs from the first usable client."""
    for client in clients or []:
        try:
            pid = str(playlist_id or "").strip()
            if not pid:
                for playlist in client.fetch_all_playlists() or []:
                    if str(playlist.get("name") or "").strip().casefold() == str(
                        playlist_name or ""
                    ).strip().casefold():
                        pid = str(playlist.get("id") or "").strip()
                        break
            if not pid:
                continue
            ids = client.get_playlist_song_ids(pid)
            if ids is not None:
                return [str(v) for v in ids]
        except Exception as exc:
            logger.debug(
                "Playlist membership readback failed (playlist=%s): %s",
                playlist_name, exc,
            )
    return None


def resolve_replacement_ids(
    clients: list[Any],
    rows: list[dict[str, Any]],
    missing_ids: Iterable[str],
) -> dict[str, str]:
    """One bounded identity lookup for stale/re-encoded Navidrome IDs.

    Matches on the stored file path when available, else an exact
    artist+title pair. Never substitutes a different recording.
    """
    by_id = {str(row.get("id") or ""): row for row in rows or []}
    resolved: dict[str, str] = {}
    for old_id in missing_ids or []:
        row = by_id.get(str(old_id))
        if not row:
            continue
        title = str(row.get("title") or "").strip()
        artist = str(row.get("artist") or row.get("album_artist") or "").strip()
        query = " ".join(part for part in (artist, title) if part).strip()
        if not query:
            continue
        for client in clients or []:
            try:
                found = (client.search(query, song_count=20) or {}).get("songs") or []
            except Exception:
                found = []
            latest = None
            for song in found:
                song_path = str(song.get("path") or "").replace("\\", "/").casefold()
                row_path = str(row.get("file_path") or "").replace("\\", "/").casefold()
                same_path = bool(song_path and row_path and song_path == row_path)
                same_identity = (
                    str(song.get("title") or "").strip().casefold() == title.casefold()
                    and str(song.get("artist") or "").strip().casefold()
                    == artist.casefold()
                )
                if same_path or same_identity:
                    latest = str(song.get("id") or "").strip()
                    if same_path:
                        break
            if latest and latest != str(old_id):
                resolved[str(old_id)] = latest
                break
    return resolved


def record_verified_membership(
    playlist_name: str,
    playlist_id: str,
    verification: dict[str, Any],
) -> bool:
    """Persist reverse membership from STORED ids, never requested ids."""
    status = verification.get("status")
    if status == STATUS_UNVERIFIED:
        # Not a failure: the write was sent but could not be read back (often
        # the import gate deferred the read). Keep the last verified reverse
        # membership, but do not log hundreds of WARNINGs for one deferred pass.
        logger.info(
            "Playlist membership not verified; retaining last verified reverse "
            "membership (playlist=%s status=%s)",
            playlist_name,
            status,
        )
        return False
    if status not in {"SUCCESS", "PARTIAL"}:
        # ⚠️ UNVERIFIED IS REFUSED TOO, AND THAT IS THE POINT. The readback
        # failed, so the playlist's REAL contents are unknown; recording the
        # requested ids as if they were stored would corrupt the reverse
        # membership that ``playlists_included_in`` reads. "We could not check"
        # must never be upgraded to "we checked and it is fine".
        logger.warning(
            "Playlist verification failed; retaining last verified reverse "
            "membership (playlist=%s status=%s)",
            playlist_name, status,
        )
        return False
    stored = verification.get("stored_ids") or []
    if not playlist_id:
        return False
    try:
        from db.repositories.playlists import record_verified_playlist

        record_verified_playlist(
            playlist_id=str(playlist_id),
            name=playlist_name,
            track_ids=[str(v) for v in stored],
        )
        return True
    except Exception as exc:
        logger.warning(
            "Verified reverse membership write failed (playlist=%s): %s",
            playlist_name, exc,
        )
        return False


def build_diagnostics(
    playlist_name: str,
    *,
    playlist_type: str,
    input_hash: str,
    rows: list[dict[str, Any]],
    selected: list[dict[str, Any]],
    excluded: list[dict[str, Any]] | None,
    verification: dict[str, Any],
    definition_version: str = "1",
    published_at: str | None = None,
    verified_at: str | None = None,
) -> dict[str, Any]:
    """Complete SPEC §16 per-playlist diagnostics payload."""
    from datetime import datetime, timezone

    excluded = excluded or []
    selected_ids = {str(row.get("id") or "") for row in selected}

    def _stars(row: dict[str, Any]) -> int:
        return int(row.get("stars") or 0)

    def _reason(entry: dict[str, Any]) -> str:
        return str(entry.get("reason") or "")

    now = datetime.now(timezone.utc).isoformat()
    return {
        "playlist_name": playlist_name,
        "playlist_type": playlist_type,
        "definition_version": definition_version,
        "playlist_input_hash": input_hash,
        "total_candidate_count": len(rows),
        "eligible_5star_count": sum(1 for r in rows if _stars(r) >= 5),
        "eligible_4star_count": sum(1 for r in rows if _stars(r) == 4),
        "selected_5star_count": sum(1 for r in selected if _stars(r) == 5),
        "selected_4star_count": sum(1 for r in selected if _stars(r) == 4),
        "excluded_below_rating_count": sum(
            1 for r in rows if _stars(r) < 4
        ),
        "excluded_genre_count": sum(
            1 for e in excluded if _reason(e) == "GENRE_MISMATCH"
        ),
        "excluded_artist_cap_count": sum(
            1 for e in excluded if _reason(e) == "ARTIST_CAP"
        ),
        "excluded_canonical_duplicate_count": sum(
            1 for e in excluded if _reason(e) in {
                "CANONICAL_DUPLICATE", "VERSION_PREFERENCE"
            }
        ),
        "excluded_version_count": sum(
            1 for e in excluded if _reason(e) == "VERSION_PREFERENCE"
        ),
        "excluded_explicit_rule_count": sum(
            1 for e in excluded
            if _reason(e) in {"EXCLUDED_ARTIST", "EXCLUDED_TRACK"}
        ),
        "requested_track_count": int(verification.get("requested_count") or 0),
        "stored_track_count": int(verification.get("stored_count") or 0),
        "unresolved_count": len(verification.get("unresolved_ids") or []),
        "missing_count": len(verification.get("missing_ids") or []),
        "unexpected_count": len(verification.get("unexpected_ids") or []),
        "publish_status": verification.get("status") or "FAILED",
        "published_at": published_at or now,
        "verified_at": verified_at or now,
        "selected_track_ids": sorted(selected_ids),
        "exclusions": [
            {
                "track_id": str(entry.get("id") or entry.get("track_id") or ""),
                "artist": entry.get("artist"),
                "title": entry.get("title"),
                "final_stars": entry.get("stars"),
                "exclusion_reason": _reason(entry),
                "canonical_dedupe_group": entry.get("canonical_song_id"),
                "artist_cap_state": entry.get("artist_cap_state"),
            }
            for entry in excluded
        ],
    }


def log_verification(
    playlist_name: str,
    verification: dict[str, Any],
    *,
    input_hash: str = "",
) -> None:
    try:
        from helpers.logging_config import log_unified

        status = verification.get("status")
        if status == "SUCCESS":
            log_unified(
                f"✅ Playlist verified '{playlist_name}' "
                f"({verification.get('stored_count')} tracks)"
            )
        elif status == STATUS_UNVERIFIED:
            # ⚠️ NOT an error. The write went through; the readback did not.
            # The old message said "FAILED ... stored=0 missing=300", which read
            # as data loss and buried the real failures among hundreds of these.
            log_unified(
                f"⚠️ Playlist written but NOT verified '{playlist_name}': "
                f"requested={verification.get('requested_count')} — the server "
                f"could not be read back (timeout), so its contents are unknown"
            )
        else:
            log_unified(
                f"⚠️ Playlist {status} '{playlist_name}': "
                f"requested={verification.get('requested_count')} "
                f"stored={verification.get('stored_count')} "
                f"missing={len(verification.get('missing_ids') or [])} "
                f"hash={input_hash[:12]}"
            )
    except Exception:
        pass

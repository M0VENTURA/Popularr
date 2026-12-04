"""Deterministic track identity and input hashes (SPEC §1.2, §9, §38).

This module computes the two identities the SPEC requires and the stable input
hash used to prove a rating/genre result cannot drift:

- ``canonical_song_id``: the underlying song/work, stable across versions;
- ``recording_id``: the specific recording/version.

Both are derived deterministically from stable fields only. Nothing here reads
playlist membership, scan timestamps or Popularr-generated tags.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping

from services.popularity.rating_v2.types import VersionClass

_CORE_EXCLUDED = frozenset({
    VersionClass.LIVE,
    VersionClass.REMIX,
    VersionClass.DEMO,
    VersionClass.RADIO_EDIT,
    VersionClass.ALTERNATE_LANGUAGE,
    VersionClass.BONUS,
})


def _get(row: Mapping[str, Any] | Any, key: str, default: Any = None) -> Any:
    try:
        return row.get(key, default)
    except AttributeError:
        return getattr(row, key, default)


def _sha1(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def _canonical_title(row: Mapping[str, Any] | Any) -> str:
    from services.popularity.rating_v2.engine import canonical_title, live_base_title

    title = str(_get(row, "title") or "")
    base = live_base_title(title) or title
    return canonical_title(base) or base.strip().casefold()


def _track_artist(row: Mapping[str, Any] | Any) -> str:
    from services.popularity.rating_v2.engine import track_artist

    return track_artist(row).strip().casefold()


def version_class(row: Mapping[str, Any] | Any) -> VersionClass:
    """Classify the recording's substantive version.

    Flags win over title heuristics; a plain "live" word in a title is not
    enough (the engine already learned that lesson).
    """
    title = str(_get(row, "title") or "").strip().casefold()
    if bool(_get(row, "is_live")) or bool(_get(row, "album_context_live")):
        return VersionClass.LIVE
    if bool(_get(row, "is_acoustic")):
        return VersionClass.ACOUSTIC
    if bool(_get(row, "is_remix")):
        return VersionClass.REMIX
    if bool(_get(row, "alternate_take")):
        return VersionClass.DEMO
    if bool(_get(row, "is_bonus")):
        return VersionClass.BONUS
    if bool(_get(row, "is_instrumental")):
        return VersionClass.INSTRUMENTAL
    if "radio edit" in title or "single edit" in title:
        return VersionClass.RADIO_EDIT
    if "instrumental" in title:
        return VersionClass.INSTRUMENTAL
    if "remix" in title:
        return VersionClass.REMIX
    if "demo" in title:
        return VersionClass.DEMO
    if "(live" in title or " - live" in title:
        return VersionClass.LIVE
    return VersionClass.STUDIO


def canonical_song_id(row: Mapping[str, Any] | Any) -> str:
    """Stable across studio/live/remix/etc."""
    artist = _track_artist(row)
    title = _canonical_title(row)
    return "song_" + _sha1(f"{artist}\x1f{title}")[:24]


def recording_id(row: Mapping[str, Any] | Any) -> str:
    """Exact recording identity: MBID when present, else version-qualified."""
    mbid = str(_get(row, "recording_mbid") or "").strip()
    if mbid:
        return mbid
    return "rec_" + _sha1(
        f"{canonical_song_id(row)}\x1f{version_class(row).value}"
    )[:24]


def core_album_id(row: Mapping[str, Any] | Any) -> str:
    from services.popularity.rating_v2.engine import album_key

    artist, album = album_key(row)
    return "album_" + _sha1(
        f"{artist.strip().casefold()}\x1f{album.strip().casefold()}"
    )[:24]


def is_core_track(row: Mapping[str, Any] | Any) -> bool:
    """Core album material: bonus/live/remix/demo/radio edits are not."""
    if bool(_get(row, "exclude_from_stats")):
        return False
    return version_class(row) not in _CORE_EXCLUDED


def core_album_membership(
    rows: list[Mapping[str, Any] | Any],
) -> dict[str, dict[str, Any]]:
    """Annotate rows with identity fields and dedupe songs inside one album.

    Returns ``{recording_id: {...}}``; a canonical song group inside the album
    marks its first core row as the one that consumes an upper-tier position and
    marks the rest as duplicates for cap purposes only.
    """
    out: dict[str, dict[str, Any]] = {}
    seen_songs: set[str] = set()
    for row in rows:
        rid = recording_id(row)
        song = canonical_song_id(row)
        core = is_core_track(row)
        duplicate = core and song in seen_songs
        if core and not duplicate:
            seen_songs.add(song)
        info = {
            "canonical_song_id": song,
            "recording_id": rid,
            "version_class": version_class(row).value,
            "core_album_id": core_album_id(row),
            "is_core_track": core,
            "duplicate_core": duplicate,
        }
        # Key by row id when available: two copies of one canonical song share
        # a recording_id and would otherwise overwrite each other, hiding the
        # duplicate marker.
        key = str(_get(row, "id") or rid)
        out[key] = info
        try:
            row["canonical_song_id"] = song
            row["recording_id"] = rid
            row["version_class"] = info["version_class"]
            row["core_album_id"] = info["core_album_id"]
            row["is_core_track"] = core
        except TypeError:
            pass
    return out


def _stable_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, default=str, separators=(",", ":"))


def config_version(config: Mapping[str, Any]) -> str:
    """Stable identifier for a normalised config block."""
    return _sha1(_stable_json(config or {}))[:16]


def rating_input_hash(
    row: Mapping[str, Any] | Any,
    *,
    engine_version: int = 2,
    config_fingerprint: str = "",
    context: Mapping[str, Any] | None = None,
) -> str:
    """Stable scoring inputs only (SPEC §38).

    Deliberately excludes scan timestamps, filesystem mtime, playlist
    membership and Popularr-generated tags.
    """
    identity = {
        "canonical_song_id": canonical_song_id(row),
        "recording_id": recording_id(row),
        "version_class": version_class(row).value,
        "core_album_id": core_album_id(row),
        "is_core_track": is_core_track(row),
    }
    evidence = {
        "listenbrainz_listens": int(_get(row, "listenbrainz_listens") or 0),
        "listenbrainz_users": int(_get(row, "listenbrainz_users") or 0),
        "releasedate": str(_get(row, "releasedate") or _get(row, "release_year") or ""),
        "catalogue_identity": str(_get(row, "catalogue_identity") or ""),
        "single_identity_confidence": _get(row, "single_identity_confidence"),
        "single_campaign_confidence": _get(row, "single_campaign_confidence"),
        "single_timing_class": str(_get(row, "single_timing_class") or ""),
        "single_release_date": str(_get(row, "single_release_date") or ""),
    }
    payload = {
        "identity": identity,
        "evidence": evidence,
        "context": dict(context or {}),
        "engine_version": int(engine_version),
        "config_version": str(config_fingerprint),
    }
    return _sha1(_stable_json(payload))


def genre_input_hash(
    row: Mapping[str, Any] | Any,
    *,
    engine_version: int = 2,
    config_fingerprint: str = "",
) -> str:
    """Stable genre evidence inputs (provider columns only, never output)."""
    payload = {
        "identity": {
            "canonical_song_id": canonical_song_id(row),
            "recording_id": recording_id(row),
        },
        "evidence": {
            "musicbrainz_genres": _get(row, "musicbrainz_genres"),
            "listenbrainz_genres": _get(row, "listenbrainz_genres"),
            "discogs_genres": _get(row, "discogs_genres"),
            "wikidata_genres": _get(row, "wikidata_genres"),
            "audiodb_genres": _get(row, "audiodb_genres"),
        },
        "engine_version": int(engine_version),
        "config_version": str(config_fingerprint),
    }
    return _sha1(_stable_json(payload))

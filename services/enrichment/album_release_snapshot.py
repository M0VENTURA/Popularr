"""One MusicBrainz release pull → the album's per-track identity and metadata.

⭐ THE ALBUM IS THE AUTHORITY; THE PER-TRACK SEARCH IS THE FALLBACK.

A release lookup already carries the recording id, the release-track id, the
release title, the length, the credits and (with the includes the client now
requests) genres, ISRCs and recording/work relations for every track on the
album. That is everything the track stage needs to identify a row. Resolving the
same row with a title+artist recording SEARCH is not only an extra request, it is
ambiguous by construction for remixes, live versions and compilations.

This module turns the one release payload into a snapshot the scan passes around:

* ``by_position`` — ``(disc, position) -> ReleaseTrackIdentity`` (the strongest key)
* ``by_title`` — normalised release title -> identities (the fallback key)
* ``recordings`` — recording MBID -> metadata from the single extraction authority
  (``MusicBrainzService.recording_metadata_from_release_track``)

Rows that do not map (album not in MusicBrainz, ambiguous edition, duplicate local
titles without a usable position, bonus tracks) simply get no identity, which is
exactly when the existing per-track search should run.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from typing import Any

import structlog

from services.popularity.popularity_matching import normalize_for_aggregation

logger = structlog.get_logger(__name__)

#: Same tolerance the album-tracklist pass used: both durations known and within 5s.
_LENGTH_TOLERANCE_MS = 5000


def _as_int(value: Any, default: int = 0) -> int:
    try:
        text = str(value if value not in (None, "") else default)
        return int(text.split("/", 1)[0].strip() or default)
    except (TypeError, ValueError, OverflowError):
        return default


def _as_float(value: Any) -> float:
    try:
        result = float(value or 0)
        return result if math.isfinite(result) and result > 0 else 0.0
    except (TypeError, ValueError, OverflowError):
        return 0.0


def length_agreement(local_seconds: Any, release_ms: Any) -> bool | None:
    """``True``/``False`` when both lengths are known, else ``None``."""
    local = _as_float(local_seconds)
    remote = _as_float(release_ms)
    if not local or not remote:
        return None
    return abs(local * 1000 - remote) <= _LENGTH_TOLERANCE_MS


def _credit_text(track: dict[str, Any]) -> str:
    credits = track.get("artist-credit") or []
    if not credits and isinstance(track.get("recording"), dict):
        credits = track["recording"].get("artist-credit") or []
    parts: list[str] = []
    for credit in credits:
        if not isinstance(credit, dict):
            continue
        artist = credit.get("artist") or {}
        name = str(
            credit.get("name")
            or (artist.get("name") if isinstance(artist, dict) else "")
            or ""
        ).strip()
        if name:
            parts.append(name + str(credit.get("joinphrase") or ""))
    return "".join(parts).strip()


def _recording_title(recording: dict[str, Any]) -> str:
    title = str(recording.get("title") or "").strip()
    comment = str(recording.get("disambiguation") or "").strip()
    return f"{title} ({comment})" if comment else title


@dataclass(frozen=True)
class ReleaseTrackIdentity:
    """One track on the release, independent of the local row that maps to it."""

    disc: int
    position: int
    release_track_mbid: str
    recording_mbid: str
    release_title: str
    recording_title: str
    length_ms: int | None
    credit: str
    ambiguous: bool = False


@dataclass(frozen=True)
class IdentityMatch:
    identity: ReleaseTrackIdentity
    by_position: bool
    length_verified: bool


@dataclass
class AlbumReleaseSnapshot:
    release_mbid: str = ""
    source: str = "missing"          # "musicbrainz" | "stored" | "missing"
    release: dict[str, Any] = field(default_factory=dict)
    by_position: dict[tuple[int, int], ReleaseTrackIdentity] = field(default_factory=dict)
    by_title: dict[str, list[ReleaseTrackIdentity]] = field(default_factory=dict)
    recordings: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: Raw recording objects from the release payload (relations, credits,
    #: ISRCs, genres), keyed by recording MBID. Passed to the cover pass so its
    #: recording-relations step does not re-fetch each track it already holds.
    recording_details: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: False when the caller forbade a network fetch (popularity-only or an album
    #: whose identity is already complete). The tracklist pass must then use the
    #: stored identities rather than quietly fetching the release itself.
    network_allowed: bool = True

    def match_local(self, track: dict[str, Any]) -> IdentityMatch | None:
        """Map a local row to a release track, or ``None`` when it does not map.

        Position first: the local track/disc number is the release's own layout,
        and a duplicate position is ambiguous rather than "first wins". A unique
        release title is the fallback. In both cases the identity is accepted, but
        ``length_verified`` is only true when BOTH durations were known and agree —
        that is what the track stage requires before it may promote a release
        title onto the file.
        """
        disc = max(1, _as_int(track.get("disc_number"), 1))
        position = _as_int(track.get("track_number"))
        local_title = str(track.get("title") or "").strip()
        local_key = normalize_for_aggregation(local_title)

        identity = self.by_position.get((disc, position)) if position > 0 else None
        if identity is not None and not identity.ambiguous:
            # ⭐ A POSITION MATCH NEEDS THE DURATION.
            #
            # The album-tracklist pass has always refused a position alias
            # without a verified length (a mislabelled or renamed file would
            # otherwise take the wrong slot's recording). The snapshot must obey
            # the same rule: "the number says so" alone is not identity.
            agreement = length_agreement(track.get("duration"), identity.length_ms)
            if agreement is True:
                return IdentityMatch(
                    identity=identity, by_position=True, length_verified=True
                )

        candidates = self.by_title.get(local_key) or []
        if len(candidates) == 1:
            identity = candidates[0]
            agreement = length_agreement(track.get("duration"), identity.length_ms)
            return IdentityMatch(
                identity=identity, by_position=False, length_verified=agreement is True
            )
        return None


def _stored_release_mbid(tracks: list[dict[str, Any]]) -> str:
    values = {
        str(t.get("musicbrainz_albumid") or t.get("musicbrainz_album_mbid") or "").strip()
        for t in tracks or []
    }
    values.discard("")
    return next(iter(values)) if len(values) == 1 else ""


def _stored_release_group_mbid(tracks: list[dict[str, Any]]) -> str:
    values = {
        str(t.get("musicbrainz_releasegroupid") or "").strip() for t in tracks or []
    }
    values.discard("")
    return next(iter(values)) if len(values) == 1 else ""


def _fetch_release(release_mbid: str) -> dict[str, Any]:
    """The raw MusicBrainz release document — durable DB cache first.

    The first lookup of a release (any scan, the album page, a download, the
    missing-track pass) persists the raw document in
    ``musicbrainz_release_raw_payloads``; every later scan re-uses the saved
    tracklist/metadata from the database instead of asking MusicBrainz again.
    """
    if not release_mbid:
        return {}
    try:
        from services.enrichment.musicbrainz_service import (
            fetch_release_raw_payload,
        )

        release = fetch_release_raw_payload(release_mbid)
        return release if isinstance(release, dict) else {}
    except Exception as exc:
        logger.debug(
            "Album release fetch failed", release_mbid=release_mbid, error=str(exc)
        )
        return {}


def _resolve_release_mbid(artist: str, album: str, tracks: list[dict[str, Any]]) -> str:
    """Stored release → cached release for the group → resolve → search."""
    stored = _stored_release_mbid(tracks)
    if stored:
        return stored

    release_group = _stored_release_group_mbid(tracks)
    if release_group:
        # ⭐ A release already cached for this group needs no resolution.
        try:
            from db.repositories import release_payload_cache

            cached_raw = release_payload_cache.get_cached_release_raw_by_group(
                release_group
            )
            if cached_raw and cached_raw.get("id"):
                return str(cached_raw["id"])
        except Exception:
            pass
        try:
            from services.enrichment.musicbrainz_service import resolve_release_id

            resolved = resolve_release_id(
                release_group, expected_track_count=len(tracks) or None
            )
            if resolved and resolved != release_group:
                return resolved
        except Exception:
            pass

    # Lazy: popularity_sources owns the release-search tie-break policy and imports
    # this module only through the scan runner, never at import time.
    try:
        from services.popularity.popularity_sources import _resolve_release_mbid as search

        return search(artist, album, tracks) or ""
    except Exception:
        return ""


def _snapshot_from_release(
    release: dict[str, Any], album: str, tracks: list[dict[str, Any]]
) -> AlbumReleaseSnapshot:
    snapshot = AlbumReleaseSnapshot(
        release_mbid=str(release.get("id") or ""),
        source="musicbrainz",
        release=release,
    )

    from services.enrichment.musicbrainz_service import get_shared_mb_service

    try:
        service = get_shared_mb_service()
    except Exception:
        service = None

    for medium in release.get("media") or []:
        if not isinstance(medium, dict):
            continue
        disc = max(1, _as_int(medium.get("position"), 1))
        for track in medium.get("tracks") or []:
            if not isinstance(track, dict):
                continue
            recording = track.get("recording") if isinstance(track.get("recording"), dict) else {}
            position = _as_int(track.get("position") or track.get("number"))
            identity = ReleaseTrackIdentity(
                disc=disc,
                position=position,
                release_track_mbid=str(track.get("id") or "").strip(),
                recording_mbid=str(recording.get("id") or "").strip(),
                release_title=str(track.get("title") or recording.get("title") or "").strip(),
                recording_title=_recording_title(recording),
                length_ms=track.get("length") or recording.get("length"),
                credit=_credit_text(track),
            )
            if position > 0:
                existing = snapshot.by_position.get((disc, position))
                if existing is not None:
                    # Duplicate position: neither row can claim it by layout.
                    snapshot.by_position[(disc, position)] = replace(
                        existing, ambiguous=True
                    )
                else:
                    snapshot.by_position[(disc, position)] = identity
            key = normalize_for_aggregation(identity.release_title)
            if key:
                snapshot.by_title.setdefault(key, []).append(identity)
            if identity.recording_mbid and service is not None:
                metadata = service.recording_metadata_from_release_track(
                    release, track, album_name=album
                )
                if metadata:
                    snapshot.recordings[identity.recording_mbid] = metadata
            if identity.recording_mbid and recording:
                # The release lookup already asked for recording-level
                # relations, so this object is the same detail a per-recording
                # ``get_recording`` would return for the cover pass's relation
                # step — minus the ``releases`` include, which that step does
                # not read from the seed. Store a copy: the snapshot must not
                # alias the parsed release payload.
                snapshot.recording_details[identity.recording_mbid] = dict(recording)

    return snapshot


def _snapshot_from_rows(
    tracks: list[dict[str, Any]], release_mbid: str, source: str
) -> AlbumReleaseSnapshot:
    """Identity from the database only — used when the album must not be fetched."""
    snapshot = AlbumReleaseSnapshot(release_mbid=release_mbid, source=source)
    for track in tracks or []:
        recording_mbid = str(
            track.get("recording_mbid")
            or track.get("mbid")
            or track.get("musicbrainz_trackid")
            or ""
        ).strip()
        if not recording_mbid:
            continue
        disc = max(1, _as_int(track.get("disc_number"), 1))
        position = _as_int(track.get("track_number"))
        identity = ReleaseTrackIdentity(
            disc=disc,
            position=position,
            release_track_mbid=str(track.get("musicbrainz_releasetrackid") or "").strip(),
            recording_mbid=recording_mbid,
            release_title=str(track.get("release_title") or track.get("title") or "").strip(),
            recording_title=str(track.get("title") or "").strip(),
            length_ms=None,
            credit=str(track.get("artist") or track.get("album_artist") or "").strip(),
        )
        if position > 0:
            snapshot.by_position.setdefault((disc, position), identity)
        key = normalize_for_aggregation(identity.release_title)
        if key:
            snapshot.by_title.setdefault(key, []).append(identity)
    return snapshot


def build_album_release_snapshot(
    artist: str,
    album: str,
    tracks: list[dict[str, Any]],
    *,
    allow_network: bool = True,
) -> AlbumReleaseSnapshot:
    """Resolve and fetch the album's release once, and parse it.

    NEVER RAISES: a failure returns an empty snapshot, which sends the scan back to
    today's per-track behaviour. A metadata optimisation must not abort an album.
    """
    if not tracks:
        return AlbumReleaseSnapshot()

    try:
        release_mbid = _resolve_release_mbid(artist, album, tracks)
    except Exception:
        release_mbid = ""

    if not allow_network:
        snapshot = _snapshot_from_rows(tracks, release_mbid, "stored")
        snapshot.network_allowed = False
        return snapshot

    if release_mbid:
        release = _fetch_release(release_mbid)
        if release:
            try:
                return _snapshot_from_release(release, album, tracks)
            except Exception as exc:
                logger.debug(
                    "Album release snapshot parse failed",
                    release_mbid=release_mbid,
                    error=str(exc),
                )
                return AlbumReleaseSnapshot(release_mbid=release_mbid)

    return AlbumReleaseSnapshot(release_mbid=release_mbid)

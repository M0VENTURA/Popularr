"""Guards that stop a genre rebuild from making an unsupported family change.

Changing a track's DOMINANT family (Rock → Reggae, Metal → Electronic, …) is a
strong claim. It must not happen on thin evidence — e.g. a VA compilation album
blend, or the track artist's genres rather than the recording's. This gate
requires exact recording identity (recording MBID or ISRC) AND at least two
independent source groups before a family change is allowed; otherwise the
current genres are kept and the reason is reported.

Source groups: MusicBrainz and ListenBrainz are the SAME group (MetaBrainz), so
they cannot corroborate each other; Discogs / Wikidata / AudioDB each count
once.
"""

from __future__ import annotations

from typing import Any, Iterable

REJECTED_FAMILY_CHANGE = "REJECTED_FAMILY_CHANGE_INSUFFICIENT_EVIDENCE"

#: Sources that share one independent vote.
_SOURCE_GROUPS: dict[str, str] = {
    "musicbrainz": "metabrainz",
    "listenbrainz": "metabrainz",
}


def _base_source(key: Any) -> str:
    return str(key or "").split("@", 1)[0].strip().casefold()


def independent_source_groups(source_keys: Iterable[Any]) -> set[str]:
    groups: set[str] = set()
    for key in source_keys or []:
        base = _base_source(key)
        if base:
            groups.add(_SOURCE_GROUPS.get(base, base))
    return groups


def _family(genres: Any) -> str:
    tokens = genres
    if isinstance(genres, str):
        tokens = [part.strip() for part in genres.replace(";", ",").split(",") if part.strip()]
    tokens = [str(t) for t in (tokens or []) if str(t or "").strip()]
    if not tokens:
        return ""
    try:
        from services.playlists.main_genres import classify_main_genre

        main = classify_main_genre(tokens)
        return str((main or {}).get("id") or "").strip()
    except Exception:
        return ""


def family_change_rejection(
    *,
    current_genres: Any,
    proposed_genres: Any,
    source_keys: Iterable[Any],
    recording_mbid: Any = "",
    isrc: Any = "",
    min_source_groups: int = 2,
    require_exact_recording: bool = True,
) -> str | None:
    """Return a rejection reason when a family change is unsupported, else None."""
    current_family = _family(current_genres)
    proposed_family = _family(proposed_genres)
    if not current_family or not proposed_family or current_family == proposed_family:
        # Not a family change (or nothing to compare): no gate.
        return None

    if require_exact_recording and not (
        str(recording_mbid or "").strip() or str(isrc or "").strip()
    ):
        return REJECTED_FAMILY_CHANGE

    if len(independent_source_groups(source_keys)) < max(1, int(min_source_groups)):
        return REJECTED_FAMILY_CHANGE

    return None

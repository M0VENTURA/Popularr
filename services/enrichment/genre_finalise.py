"""Canonical genre output finalisation, provenance and invariant validation.

Every genre write path calls ``finalise_genres`` before storing ``genres``.
The finaliser enforces the report-28 invariants and derives markers only from
authoritative state (cover flag/match, album live/acoustic match, or vocabulary
scope confirmation). Provider tag strings such as "Cover", "Live" and
"Soundtrack" are evidence hints only and never create markers by themselves.
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Mapping

import structlog

from services.enrichment.genre_vocabulary import (
    KIND_ATTRIBUTE,
    KIND_CONTENT,
    KIND_GENRE,
    KIND_GEOGRAPHY,
    KIND_JUNK,
    KIND_MOOD,
    KIND_UNKNOWN,
    SOURCE_GROUP_OF,
    Vocabulary,
    get_vocabulary,
    normalize_token,
)

logger = structlog.get_logger(__name__)

PERFORMANCE_MARKERS: tuple[str, ...] = (
    "Cover",
    "Live",
    "Acoustic",
    "Unplugged",
    "Remix",
    "Instrumental",
    "Remaster",
)
_MARKER_CASEFOLD = {m.casefold(): m for m in PERFORMANCE_MARKERS}

_COVER_TITLE_RE = re.compile(
    r"(?:[\(\[]\s*([^)\]]+?)\s+cover\s*[\)\]]|\bcover\s+of\b|\boriginally\s+by\b)",
    re.IGNORECASE,
)
_LIVE_TITLE_RE = re.compile(r"(?:[\(\[]\s*live\b|[-\u2013\u2014]\s*live\b)", re.IGNORECASE)
_ACOUSTIC_TITLE_RE = re.compile(r"(?:[\(\[]\s*acoustic\b|[-\u2013\u2014]\s*acoustic\b)", re.IGNORECASE)
_UNPLUGGED_TITLE_RE = re.compile(r"(?:[\(\[]\s*unplugged\b|[-\u2013\u2014]\s*unplugged\b)", re.IGNORECASE)
_INSTRUMENTAL_TITLE_RE = re.compile(r"(?:[\(\[]\s*instrumental\b|[-\u2013\u2014]\s*instrumental\b)", re.IGNORECASE)
_REMASTER_TITLE_RE = re.compile(r"(?:[\(\[]\s*remaster(?:ed)?\b|[-\u2013\u2014]\s*remaster(?:ed)?\b)", re.IGNORECASE)

_ALBUM_TYPE_FIELDS = (
    "musicbrainz_albumtype",
    "musicbrainz_album_type",
    "spotify_album_type",
    "releasetype",
    "detected_album_type",
    "album_type",
    "musicbrainz_secondary_type_raw",
)

_CORE_LIMIT_DEFAULT = 3
_MARKER_LIMIT_DEFAULT = 2


def _get(row: Any, key: str, default: Any = None) -> Any:
    if row is None:
        return default
    if isinstance(row, Mapping):
        return row.get(key, default)
    try:
        return row[key]
    except Exception:
        return getattr(row, key, default)


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().casefold() in ("1", "true", "yes", "on")


def _as_list(value: Any) -> list[str]:
    if not value:
        return []
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                import json

                parsed = json.loads(text)
                if isinstance(parsed, list):
                    return [str(v).strip() for v in parsed if str(v).strip()]
            except Exception:
                pass
        return [part.strip() for part in re.split(r"[;,|\\]", text) if part.strip()]
    if isinstance(value, (list, tuple, set)):
        out: list[str] = []
        for item in value:
            out.extend(_as_list(item))
        return out
    return [str(value).strip()]


def _row_release_types(row: Any, album_context: Mapping[str, Any] | None = None,
                       release_types: Iterable[str] = ()) -> list[str]:
    values = [str(v).strip() for v in (release_types or ()) if str(v or "").strip()]
    for source in (row, album_context or {}):
        for field in _ALBUM_TYPE_FIELDS:
            raw = _get(source, field)
            if raw:
                values.extend(
                    part.strip()
                    for part in re.split(r"[,/+&]|\\band\\b", str(raw), flags=re.IGNORECASE)
                    if part.strip()
                )
    seen: set[str] = set()
    out: list[str] = []
    for value in values:
        key = value.casefold()
        if key not in seen:
            seen.add(key)
            out.append(value)
    return out


def _album_state(row: Any, album_context: Mapping[str, Any] | None = None) -> dict[str, Any]:
    types = [t.casefold() for t in _row_release_types(row, album_context)]
    album_title = str(
        _get(row, "album") or _get(album_context or {}, "album") or album_context.get("album_title")
        if album_context else (_get(row, "album") or "")
    ).strip()
    live = any("live" in t for t in types) or any(
        _truthy(_get(src, key))
        for src in (row, album_context or {})
        for key in (
            "album_context_live",
            "is_live_album",
            "live_album",
            "is_live",
        )
    )
    acoustic = any(("acoustic" in t or "unplugged" in t) for t in types) or any(
        _truthy(_get(src, key))
        for src in (row, album_context or {})
        for key in (
            "album_context_acoustic",
            "album_context_unplugged",
            "is_acoustic_album",
            "acoustic_album",
            "is_unplugged",
            "is_acoustic",
        )
    )
    if not live and album_title:
        from services.catalog.album_classification_service import is_live_or_alternate_album

        if is_live_or_alternate_album(album_title):
            live = True
    return {
        "release_types": _row_release_types(row, album_context, ()),
        "album_title": album_title,
        "live_album": bool(live),
        "acoustic_album": bool(acoustic),
    }


def _lookup_entry(vocab: Vocabulary, value: Any):
    classification = vocab.classify(value)
    if classification.kind == KIND_GENRE:
        return vocab.genres.get(classification.canonical)
    return None


def _marker_display(vocab: Vocabulary, value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    perf = _MARKER_CASEFOLD.get(raw.casefold())
    if perf:
        return perf
    classification = vocab.classify(raw)
    if classification.kind == KIND_GENRE:
        entry = vocab.genres.get(classification.canonical)
        if entry and entry.scope.is_marker:
            return entry.display
    return ""


def _is_marker_value(vocab: Vocabulary, value: Any) -> bool:
    return bool(_marker_display(vocab, value))


def _marker_limit(vocab: Vocabulary) -> int:
    try:
        from helpers.config_helpers import get_genre_selection_config

        raw = get_genre_selection_config() or {}
        clamp = raw.get("candidate_clamp") if isinstance(raw.get("candidate_clamp"), dict) else {}
        value = clamp.get("markers") if "markers" in clamp else raw.get("markers")
        if value is not None:
            return max(0, int(value))
    except Exception:
        pass
    try:
        block = (vocab.evidence_policy or {}).get("markers") or {}
        if block.get("max_markers") is not None:
            return max(0, int(block["max_markers"]))
    except Exception:
        pass
    return _MARKER_LIMIT_DEFAULT


def _core_limit() -> int:
    try:
        from helpers.config_helpers import get_genre_track_limit

        return max(1, int(get_genre_track_limit()))
    except Exception:
        return _CORE_LIMIT_DEFAULT


def _ordered_marker_present(scope: Any, *, album_title: str, track_title: str,
                            release_types: list[str]) -> list[str]:
    from services.enrichment.genre_scope import confirmations_for

    matched = confirmations_for(
        scope,
        album_title=album_title,
        track_title=track_title,
        release_types=release_types,
    )
    if matched:
        return matched
    # Christmas-style markers declare confirm_title_patterns and may match the
    # album title too (e.g. an album called "Christmas Album").
    for pattern in scope.confirm_title_patterns:
        try:
            if pattern and re.search(pattern, f"{track_title} {album_title}", re.IGNORECASE):
                return ["title_pattern"]
        except re.error:
            continue
    return []


def derive_markers(
    row: Any = None,
    *,
    vocab: Vocabulary | None = None,
    album_context: Mapping[str, Any] | None = None,
    release_types: Iterable[str] = (),
    selected: Iterable[str] | None = None,
    track_title: str | None = None,
) -> dict[str, Any]:
    """Derive authoritative genre markers and the flag corrections they imply."""
    vocab = vocab or get_vocabulary()
    state = _album_state(row, album_context)
    types = _row_release_types(row, album_context, release_types)
    title = str(track_title if track_title is not None else (_get(row, "title") or "")).strip()
    album_title = state["album_title"]
    markers: list[str] = []
    seen: set[str] = set()
    flag_updates: dict[str, Any] = {}

    def _add(name: str) -> None:
        display = _marker_display(vocab, name) or str(name or "").strip()
        if not display:
            return
        key = display.casefold()
        if key not in seen:
            seen.add(key)
            markers.append(display)

    # Cover: authoritative flag, or explicit "(X Cover)" title which sets the flag.
    title_cover = bool(_COVER_TITLE_RE.search(title))
    if _truthy(_get(row, "is_cover")) or title_cover:
        _add("Cover")
        if title_cover and not _truthy(_get(row, "is_cover")):
            flag_updates["is_cover"] = True

    # Live: album match is constant for every track; explicit title override
    # handles a bonus track; version_class must agree with is_live.
    version_class = str(_get(row, "version_class") or "").strip().casefold()
    title_live = bool(_LIVE_TITLE_RE.search(title))
    row_live = _truthy(_get(row, "is_live")) or _truthy(_get(row, "album_context_live"))
    if state["live_album"] or row_live or title_live or version_class == "live":
        _add("Live")
        if not _truthy(_get(row, "is_live")):
            flag_updates["is_live"] = True
        if version_class != "live":
            flag_updates["version_class"] = "live"

    # Acoustic/Unplugged: same album/title authority.
    title_unplugged = bool(_UNPLUGGED_TITLE_RE.search(title))
    title_acoustic = bool(_ACOUSTIC_TITLE_RE.search(title))
    row_acoustic = _truthy(_get(row, "is_acoustic")) or bool(
        version_class in ("acoustic", "unplugged")
    )
    if title_unplugged or row_acoustic and version_class == "unplugged":
        _add("Unplugged")
        if not _truthy(_get(row, "is_acoustic")):
            flag_updates["is_acoustic"] = True
    elif state["acoustic_album"] or row_acoustic or title_acoustic:
        _add("Acoustic")
        if not _truthy(_get(row, "is_acoustic")):
            flag_updates["is_acoustic"] = True
    elif version_class == "acoustic":
        _add("Acoustic")
        flag_updates["is_acoustic"] = True

    if version_class == "instrumental" or _INSTRUMENTAL_TITLE_RE.search(title):
        _add("Instrumental")
    if _truthy(_get(row, "is_remix")):
        _add("Remix")

    # Vocabulary markers: Soundtrack/Christmas need scope confirmation;
    # Comedy remains a selected marker (never a core slot).
    selected_values = list(selected or ())
    selected_entries = {
        vocab.classify(value).canonical
        for value in selected_values
        if vocab.classify(value).kind == KIND_GENRE
    }
    for entry in vocab.genres.values():
        if not entry.scope.is_marker:
            continue
        if entry.id == "soundtrack":
            if _ordered_marker_present(
                entry.scope,
                album_title=album_title,
                track_title=title,
                release_types=types,
            ):
                _add(entry.display)
        elif entry.id == "christmas":
            if _ordered_marker_present(
                entry.scope,
                album_title=album_title,
                track_title=title,
                release_types=types,
            ):
                _add(entry.display)
        elif entry.id == "comedy":
            if entry.id in selected_entries:
                _add(entry.display)

    order = list(((vocab.evidence_policy or {}).get("markers") or {}).get("order") or ())
    rank = {str(gid).casefold(): i for i, gid in enumerate(order)}
    perf_rank = {
        marker.casefold(): i for i, marker in enumerate(PERFORMANCE_MARKERS)
    }

    def _sort_key(marker: str) -> tuple[int, int, str]:
        entry = _lookup_entry(vocab, marker)
        key = marker.casefold()
        if entry is not None:
            return (0, rank.get(str(entry.id).casefold(), len(order)), key)
        return (1, perf_rank.get(key, len(perf_rank)), key)

    # Vocabulary markers in declared order first; performance markers after.
    markers.sort(key=_sort_key)
    limit = _marker_limit(vocab)
    if limit is not None:
        markers = markers[:limit]
    return {
        "markers": markers,
        "flag_updates": flag_updates,
        "album_live": state["live_album"],
        "album_acoustic": state["acoustic_album"],
    }


def _entry_family(entry: Any) -> str:
    return str(getattr(entry, "family", "") or getattr(entry, "id", "") or "").casefold()


def _is_ancestor(ancestor_id: str, child_id: str, vocab: Vocabulary) -> bool:
    child = vocab.genres.get(child_id)
    if child is None:
        return False
    return ancestor_id in child.ancestors(vocab.genres)


def _canonical_display(vocab: Vocabulary, raw: Any) -> tuple[str, str]:
    """Return ``(best_display, entry_id)`` or ``("", "")`` for unknown/noise."""
    classification = vocab.classify(raw)
    if classification.kind != KIND_GENRE:
        return "", ""
    entry = vocab.genres.get(classification.canonical)
    if entry is None:
        return "", ""
    return entry.display, entry.id


def _source_group_for(key: str) -> str:
    base = str(key or "").split("@", 1)[0].strip().casefold()
    if base in ("discogs_genre", "discogs_style"):
        return "discogs"
    if base in ("canonical_studio", "canonical"):
        return "canonical_studio"
    return SOURCE_GROUP_OF.get(base, base)


def provenance_for_genres(
    genres: Iterable[str],
    *,
    source_map: Mapping[str, Any] | None = None,
    row: Any = None,
    vocab: Vocabulary | None = None,
    manual: bool = False,
    candidate_sources: Mapping[str, Iterable[str]] | None = None,
    marker_info: Mapping[str, Any] | None = None,
) -> dict[str, list[str]]:
    """Per-genre contributing independent source groups (canonical display keys)."""
    vocab = vocab or get_vocabulary()
    out: dict[str, list[str]] = {}
    marker_set = {
        m.casefold() for m in (marker_info or {}).get("markers", [])
    } | _MARKER_CASEFOLD.keys()
    selected = [str(g).strip() for g in genres or () if str(g or "").strip()]

    # Build candidate source map by canonical id and display.
    candidate_groups: dict[str, set[str]] = {}
    for key, sources in (candidate_sources or {}).items():
        display, gid = _canonical_display(vocab, key)
        groups = {_source_group_for(s) for s in (sources or ()) if str(s or "").strip()}
        if groups:
            if gid:
                candidate_groups.setdefault(gid, set()).update(groups)
            candidate_groups.setdefault(normalize_token(key), set()).update(groups)

    def _values_for_provenance(source_key: str, raw_values: Any) -> list[str]:
        base = str(source_key or "").split("@", 1)[0].strip().casefold()
        values = _as_list(raw_values)
        if base not in ("discogs_style", "discogs_styles"):
            return values
        out: list[str] = []
        for item in values:
            text = item.strip()
            if text.startswith("[") or text.startswith("{"):
                try:
                    import json

                    parsed = json.loads(text)
                    if isinstance(parsed, list):
                        items = parsed
                    else:
                        items = [parsed]
                except Exception:
                    items = [item]
            else:
                items = [item]
            for entry in items:
                if isinstance(entry, Mapping):
                    name = entry.get("name") or entry.get("style")
                    if name:
                        out.append(str(name))
                else:
                    out.append(str(entry))
        return out

    source_groups: dict[str, set[str]] = {}
    for source_key, raw_values in (source_map or {}).items():
        group = _source_group_for(source_key)
        for raw in _values_for_provenance(source_key, raw_values):
            display, gid = _canonical_display(vocab, raw)
            if gid:
                source_groups.setdefault(gid, set()).add(group)
                source_groups.setdefault(normalize_token(display), set()).add(group)

    # Row-provider fallback (for callers that only have the track row).
    if row is not None and not source_groups:
        for source, column in (
            ("musicbrainz", "musicbrainz_genres"),
            ("discogs", "discogs_genres"),
            ("discogs_style", "discogs_styles"),
            ("listenbrainz", "listenbrainz_genres"),
            ("wikidata", "wikidata_genres"),
            ("audiodb", "audiodb_genres"),
            ("essentia", "essentia_genres"),
        ):
            for raw in _values_for_provenance(source, _get(row, column)):
                display, gid = _canonical_display(vocab, raw)
                if gid:
                    source_groups.setdefault(gid, set()).add(
                        _source_group_for(source)
                    )
                    source_groups.setdefault(normalize_token(display), set()).add(
                        _source_group_for(source)
                    )

    for value in selected:
        display, gid = _canonical_display(vocab, value)
        key_display = display or value
        key_id = gid or normalize_token(value)
        groups: set[str] = set()
        if manual:
            groups.add("manual")
        elif key_display.casefold() in marker_set:
            entry = vocab.genres.get(gid) if gid else None
            if entry and entry.scope.is_marker:
                groups.update({"marker", "scope_confirmation"})
            elif key_display.casefold() == "cover":
                groups.add("cover_match")
            elif key_display.casefold() in ("live", "acoustic", "unplugged"):
                groups.add("album_match")
            else:
                groups.add("marker")
        if not groups:
            groups.update(candidate_groups.get(key_id, set()))
            groups.update(candidate_groups.get(normalize_token(value), set()))
            groups.update(source_groups.get(key_id, set()))
            groups.update(source_groups.get(normalize_token(key_display), set()))
        if not groups and not manual:
            groups.add("popularr_generated")
        out[key_display] = sorted(groups)
    return out


def _entry_root_id(entry: Any, vocab: Vocabulary) -> str:
    if entry is None:
        return ""
    ancestors = entry.ancestors(vocab.genres)
    for ancestor_id in reversed(ancestors):
        ancestor = vocab.genres.get(ancestor_id)
        if ancestor is not None and int(getattr(ancestor, "specificity", 0) or 0) == 0:
            return ancestor_id
    return ancestors[-1] if ancestors else entry.id


def source_map_for_row(row: Any) -> dict[str, Any]:
    """Provider columns on one row as an entity-labelled selector source map."""
    from services.enrichment.genre_sources import with_manual

    entity_by_source = {
        "discogs": "album",
        "discogs_genre": "album",
        "discogs_style": "album",
        "audiodb": "artist",
        "wikidata": "artist",
        "essentia": "track",
        "manual": "track",
    }
    source_alias = {"discogs": "discogs_genre"}
    out: dict[str, Any] = {}
    for source, column in with_manual():
        raw = _get(row, column)
        if not raw:
            continue
        if isinstance(raw, str) and raw.strip().lower() in ("", "[]", "{}", "null", "none"):
            continue
        source = source_alias.get(source, source)
        entity = entity_by_source.get(source, "track")
        out[f"{source}@{entity}"] = raw
    return out


def compute_artist_genre_profile(
    rows: Iterable[Mapping[str, Any]] | Iterable[Any],
    *,
    vocab: Vocabulary | None = None,
) -> dict[str, Any]:
    """Per-artist family/root shares used by artist_profile_guard.

    Counts each track once per family root; ignores rows with no musical genres.
    """
    vocab = vocab or get_vocabulary()
    total = 0
    root_counts: dict[str, int] = {}
    genre_counts: dict[str, int] = {}
    for row in rows or ():
        total += 1
        roots_for_track: set[str] = set()
        id_counts: dict[str, int] = {}
        for raw in _as_list(_get(row, "genres")):
            display, gid = _canonical_display(vocab, raw)
            if not gid:
                continue
            entry = vocab.genres.get(gid)
            root = _entry_root_id(entry, vocab)
            if root:
                roots_for_track.add(root)
            id_counts[gid] = id_counts.get(gid, 0) + 1
        for root in roots_for_track:
            root_counts[root] = root_counts.get(root, 0) + 1
        for gid, count in id_counts.items():
            genre_counts[gid] = genre_counts.get(gid, 0) + count
    root_shares = {
        root: (count / total if total else 0.0)
        for root, count in root_counts.items()
    }
    dominant_root = (
        max(root_counts, key=lambda root: (root_counts[root], root)) if root_counts else ""
    )
    dominant_genres = [
        gid for gid, _ in sorted(genre_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    return {
        "total_tracks": total,
        "root_counts": root_counts,
        "root_shares": root_shares,
        "dominant_root": dominant_root,
        "dominant_genres": dominant_genres,
    }


_COMPILATION_TITLE_RE = re.compile(
    r"^\s*spotify\b|release\s+radar|discover\s+weekly", re.IGNORECASE
)


def is_compilation_or_playlist_album(
    row: Any,
    album_context: Mapping[str, Any] | None = None,
    release_types: Iterable[str] = (),
) -> bool:
    state = _album_state(row, album_context)
    types = _row_release_types(row, album_context, release_types)
    if any("compilation" in str(t).casefold() for t in types):
        return True
    if _truthy(_get(row, "is_compilation")):
        return True
    return bool(_COMPILATION_TITLE_RE.search(state.get("album_title") or ""))


def build_studio_source_index(rows: Iterable[Any]) -> dict[str, list[Any]]:
    """Index track rows by canonical identity for O(1) studio-row lookup.

    ⭐ ONE PASS INSTEAD OF A FULL-LIBRARY SCAN PER COMPILATION TRACK.

    ``canonical_studio_source_map(row, rows=rows)`` walked every row of the
    library for each compilation track. In the genre resync that is
    compilation_tracks × library_rows — measured at 20k rows: 1.4 s per call,
    ~4k compilation rows → >1.5 h, and hours at 69k. Build this index once and
    pass it as ``row_index=`` to ``canonical_studio_source_map``.
    """
    index: dict[str, list[Any]] = {}
    for candidate in rows or ():
        song_id = str(_get(candidate, "canonical_song_id") or "").strip()
        if song_id:
            index.setdefault(f"canonical_song_id:{song_id}", []).append(candidate)
        recording_mbid = str(_get(candidate, "recording_mbid") or "").strip()
        if recording_mbid:
            index.setdefault(f"recording_mbid:{recording_mbid}", []).append(candidate)
    return index


def canonical_studio_source_map(
    row: Any,
    *,
    rows: Iterable[Any] | None = None,
    row_index: Mapping[str, list[Any]] | None = None,
    vocab: Vocabulary | None = None,
    allow_db: bool = False,
) -> dict[str, Any]:
    """Evidence from a track's canonical studio/non-compilation row.

    ``canonical_song_id`` is preferred, then ``recording_mbid``. Album/playlist
    compilation tags must not paint a track; canonical studio evidence is merged
    as track-level evidence by callers.

    ``row_index`` (from :func:`build_studio_source_index`) avoids the linear
    scan of ``rows``; callers that pass a whole library should always build and
    pass one.
    """
    vocab = vocab or get_vocabulary()
    keys = [
        ("canonical_song_id", str(_get(row, "canonical_song_id") or "").strip()),
        ("recording_mbid", str(_get(row, "recording_mbid") or "").strip()),
    ]
    keys = [(k, v) for k, v in keys if v]
    if not keys:
        return {}
    row_id = str(_get(row, "id") or "")

    def _matches(candidate: Any) -> bool:
        if str(_get(candidate, "id") or "") == row_id:
            return False
        if is_compilation_or_playlist_album(candidate):
            return False
        for key_name, key_val in keys:
            if str(_get(candidate, key_name) or "").strip() == key_val:
                return True
        return False

    found = None
    if row_index is not None:
        # Indexed lookup: candidates are the rows sharing this identity.
        indexed_candidates: list[Any] = []
        for key_name, key_val in keys:
            indexed_candidates.extend(
                row_index.get(f"{key_name}:{key_val}", ()) or ()
            )
        candidate_iter: Iterable[Any] = indexed_candidates
    else:
        candidate_iter = rows or ()
    for candidate in candidate_iter:
        if _matches(candidate):
            found = candidate
            break
    if found is None and allow_db:
        try:
            from sqlalchemy import text
            from db.engine import db_session
            from db.repositories.popularity_repository import parse_genre_value as _parse

            del _parse
            clauses = []
            params: dict[str, Any] = {}
            for idx, (key_name, value) in enumerate(keys):
                clauses.append(f"{key_name} = :k{idx}")
                params[f"k{idx}"] = value
            where = " OR ".join(clauses)
            with db_session() as session:
                result = session.execute(
                    text(
                        "SELECT * FROM tracks WHERE (" + where + ") "
                        "AND CAST(id AS TEXT) <> :row_id "
                        "LIMIT 20"
                    ),
                    {**params, "row_id": row_id},
                ).mappings().all()
            for candidate in result:
                if _matches(candidate):
                    found = candidate
                    break
        except Exception:
            found = None
    if found is None:
        return {}
    studio_map = source_map_for_row(found)
    # Canonical evidence is the recording's own evidence; promote entity levels
    # to track while preserving the provider source key.
    out: dict[str, Any] = {}
    for key, value in studio_map.items():
        source = str(key).split("@", 1)[0]
        if source in ("manual",):
            continue
        target_key = f"{source}@track"
        existing = out.get(target_key)
        if existing is None:
            out[target_key] = list(_as_list(value)) if not isinstance(value, list) else list(value)
        else:
            existing.extend(_as_list(value))
    return out


def _metal_rock_allows_rock(
    metal_entries: list[Any],
    rock_entries: list[Any],
) -> bool:
    if not metal_entries or not rock_entries:
        return True
    metal_ids = {e.id for e in metal_entries}
    if not metal_ids or not metal_ids <= {"nu_metal", "alternative_metal"}:
        return False
    companions = {"hard_rock", "post_grunge"}
    if any(e.id not in companions for e in rock_entries):
        return False
    return True


def finalise_genres(
    selected: Iterable[Any],
    *,
    row: Any = None,
    album_context: Mapping[str, Any] | None = None,
    release_types: Iterable[str] = (),
    vocab: Vocabulary | None = None,
    source_map: Mapping[str, Any] | None = None,
    candidate_sources: Mapping[str, Iterable[str]] | None = None,
    manual: bool = False,
    track_title: str | None = None,
    album_family_majority: Mapping[str, float] | None = None,
) -> dict[str, Any]:
    """Final canonical genre payload for writing.

    Returns core/markers/genres, provenance, flag updates, unknown tokens and
    violations for the finalised value.
    """
    vocab = vocab or get_vocabulary()
    unknown: list[str] = []
    explicit_markers: list[str] = []
    core_entries: list[tuple[str, str, Any]] = []  # (display, id, entry)
    seen_ids: set[str] = set()

    raw_values: list[str] = []
    if isinstance(selected, str):
        raw_values.extend(_as_list(selected))
    else:
        for item in selected or ():
            if isinstance(item, Mapping):
                value = item.get("genre") or item.get("display") or item.get("name") or ""
            else:
                value = item
            raw_values.extend(_as_list(value))

    for raw in raw_values:
        marker_display = _marker_display(vocab, raw)
        if marker_display:
            # Provider/performer marker strings are hints; derive_markers owns
            # whether the authoritative marker is emitted. A MANUAL edit may
            # explicitly name a marker and it is preserved (never overwritten).
            if manual:
                explicit_markers.append(marker_display)
            continue
        classification = vocab.classify(raw)
        if classification.kind != KIND_GENRE:
            if classification.kind in (KIND_UNKNOWN, KIND_JUNK):
                unknown.append(str(raw))
            continue
        entry = vocab.genres.get(classification.canonical)
        if entry is None:
            unknown.append(str(raw))
            continue
        if entry.scope.is_marker:
            continue
        if entry.id in seen_ids:
            continue
        seen_ids.add(entry.id)
        core_entries.append((entry.display, entry.id, entry))

    # --- hierarchy / redundancy / metal-rock invariants ---
    if not manual:
        # Metal supersedes rock except approved crossover companions — UNLESS the
        # album's own tracks majority-favour rock. The selector's album-majority
        # gate already decided for coexistence there (rock may not be stripped
        # from an album whose tracks favour rock); re-stripping it here would
        # silently discard the album_family_majority decision.
        metal = [e for _, _, e in core_entries if _entry_family(e) == "metal"]
        rock = [e for _, _, e in core_entries if _entry_family(e) == "rock"]
        _rock_is_album_majority = False
        if album_family_majority:
            try:
                _rock_share = float(album_family_majority.get("rock", 0.0) or 0.0)
                _metal_share = float(album_family_majority.get("metal", 0.0) or 0.0)
            except (TypeError, ValueError):
                _rock_share = _metal_share = 0.0
            _rock_is_album_majority = _rock_share > 0.5 and _metal_share <= 0.5
        if (
            metal
            and rock
            and not _metal_rock_allows_rock(metal, rock)
            and not _rock_is_album_majority
        ):
            core_entries = [
                (d, gid, e) for d, gid, e in core_entries if _entry_family(e) != "rock"
            ]

        # Remove roots when a specific genre of their family is present.
        try:
            from services.enrichment.genre_selection import (
                DEFAULT_CONDITIONAL_KEEP,
                DEFAULT_KEEP_TOGETHER,
            )

            _keep_pairs = {
                "|".join(sorted(str(x) for x in pair))
                for pair in set(DEFAULT_KEEP_TOGETHER) | set(DEFAULT_CONDITIONAL_KEEP)
            }
        except Exception:
            _keep_pairs = set()
        present_ids = {gid for _, gid, _ in core_entries}
        core_entries = [
            (d, gid, e)
            for d, gid, e in core_entries
            if not (
                int(getattr(e, "specificity", 0) or 0) == 0
                and any(
                    _entry_family(other) == _entry_family(e)
                    and int(getattr(other, "specificity", 0) or 0) > 0
                    and _is_ancestor(gid, oid, vocab)
                    and "|".join(sorted((gid, oid))) not in _keep_pairs
                    for _, oid, other in core_entries
                    if oid != gid
                )
            )
        ]

        # Remove an ancestor when an evidenced descendant is selected, except
        # pairs the collection policy explicitly keeps together.
        core_entries = [
            (d, gid, e)
            for d, gid, e in core_entries
            if not any(
                oid != gid
                and _is_ancestor(gid, oid, vocab)
                and "|".join(sorted((gid, oid))) not in _keep_pairs
                for _, oid, _ in core_entries
            )
        ]

        # Declared redundancy: the list belongs to the genre that loses.
        present_ids = {gid for _, gid, _ in core_entries}
        core_entries = [
            (d, gid, e)
            for d, gid, e in core_entries
            if not any(
                rid in present_ids
                for rid in (getattr(e, "redundant_with", ()) or ())
                if rid != gid
            )
        ]

    # Dedupe/cap core (manual values are preserved by the caller; generated
    # output is always capped).
    limit = _core_limit()
    if not manual and len(core_entries) > limit:
        core_entries = core_entries[:limit]
    core = [display for display, _, _ in core_entries]

    marker_info = derive_markers(
        row,
        vocab=vocab,
        album_context=album_context,
        release_types=release_types,
        selected=raw_values,
        track_title=track_title,
    )
    if manual and explicit_markers:
        marker_info = dict(marker_info)
        marker_info["markers"] = list(dict.fromkeys(explicit_markers))
        flag_updates = dict(marker_info.get("flag_updates") or {})
        for marker in explicit_markers:
            key = marker.casefold()
            if key == "cover":
                flag_updates["is_cover"] = True
            elif key == "live":
                flag_updates["is_live"] = True
                flag_updates["version_class"] = "live"
            elif key in ("acoustic", "unplugged"):
                flag_updates["is_acoustic"] = True
            elif key == "remix":
                flag_updates["is_remix"] = True
        marker_info["flag_updates"] = flag_updates
    markers = [
        m for m in marker_info["markers"]
        if m.casefold() not in {c.casefold() for c in core}
    ]
    markers = markers[: _marker_limit(vocab)]
    genres = core + [m for m in markers if m.casefold() not in {c.casefold() for c in core}]

    source_groups = provenance_for_genres(
        genres,
        source_map=source_map,
        row=row,
        vocab=vocab,
        manual=manual,
        candidate_sources=candidate_sources,
        marker_info=marker_info,
    )
    result = {
        "core_genres": core,
        "markers": markers,
        "genres": genres,
        "genre_source": "user_manual" if manual else "popularr_generated",
        "genre_source_groups": source_groups,
        "flag_updates": dict(marker_info.get("flag_updates") or {}),
        "unknown_values": sorted({u for u in unknown if u}),
        "marker_info": marker_info,
    }
    # Validation payload mirrors what would be stored.
    validation_row = {
        "genres": ", ".join(genres),
        "genre_source": result["genre_source"],
        "genre_source_groups": source_groups,
        "is_cover": result["flag_updates"].get("is_cover", _get(row, "is_cover")),
        "is_live": result["flag_updates"].get("is_live", _get(row, "is_live")),
        "is_acoustic": result["flag_updates"].get("is_acoustic", _get(row, "is_acoustic")),
        "version_class": result["flag_updates"].get(
            "version_class", _get(row, "version_class")
        ),
        "album": _get(row, "album"),
        "title": _get(row, "title"),
        "musicbrainz_albumtype": _get(row, "musicbrainz_albumtype"),
        "releasetype": _get(row, "releasetype"),
        "detected_album_type": _get(row, "detected_album_type"),
        "album_type": _get(row, "album_type"),
    }
    result["violations"] = validate_track_genres(validation_row, vocab=vocab)
    return result


def validate_track_genres(
    row: Any,
    *,
    vocab: Vocabulary | None = None,
    settings: Any = None,
) -> list[str]:
    """Stable invariant-violation codes for one stored or candidate row."""
    vocab = vocab or get_vocabulary()
    tokens = _as_list(_get(row, "genres"))
    violations: set[str] = set()

    core: list[tuple[str, str, Any]] = []
    markers: list[str] = []
    seen_keys: set[str] = set()
    first_marker_index = None
    for index, token in enumerate(tokens):
        key = normalize_token(token)
        if key in seen_keys:
            violations.add("DUPLICATE_TOKEN")
        seen_keys.add(key)
        marker_display = _marker_display(vocab, token)
        if marker_display:
            markers.append(marker_display)
            if first_marker_index is None:
                first_marker_index = index
            continue
        classification = vocab.classify(token)
        if classification.kind != KIND_GENRE:
            if classification.kind == KIND_JUNK:
                violations.add("NOISE_VALUE")
            else:
                violations.add("NON_GENRE_TOKEN")
            continue
        entry = vocab.genres.get(classification.canonical)
        if entry is None:
            violations.add("UNKNOWN_VALUE")
            continue
        if entry.scope.is_marker:
            markers.append(entry.display)
            if first_marker_index is None:
                first_marker_index = index
        else:
            core.append((entry.display, entry.id, entry))

    max_core = _core_limit()
    if len(core) > max_core:
        violations.add("CORE_LIMIT_EXCEEDED")
    if len(markers) > _marker_limit(vocab):
        violations.add("MARKER_LIMIT_EXCEEDED")

    # A marker before the last core token is sitting in the core positions.
    if markers and core and first_marker_index is not None and first_marker_index < len(core):
        violations.add("MARKER_IN_CORE")
    if not core and markers:
        # Marker-only rows are legal (e.g. Christmas) but report if markers were
        # expected after musical output. No core limit violation.
        pass

    # Order/composition invariant: markers must follow all core entries.
    if markers and core:
        last_core_index = max(
            (
                i for i, t in enumerate(tokens)
                if _marker_display(vocab, t) == ""
                and (lambda e: e is not None and not e.scope.is_marker)(
                    _lookup_entry(vocab, t)
                )
            ),
            default=-1,
        )
        if first_marker_index is not None and first_marker_index < last_core_index:
            violations.add("GENRES_NOT_CORE_PLUS_MARKERS")

    core_ids = [gid for _, gid, _ in core]
    present = set(core_ids)
    metal = [e for _, _, e in core if _entry_family(e) == "metal"]
    rock = [e for _, _, e in core if _entry_family(e) == "rock"]
    if metal and rock and not _metal_rock_allows_rock(metal, rock):
        violations.add("METAL_ROCK_CONFLICT")

    try:
        from services.enrichment.genre_selection import (
            DEFAULT_CONDITIONAL_KEEP,
            DEFAULT_KEEP_TOGETHER,
        )

        _keep_pairs = {
            "|".join(sorted(str(x) for x in pair))
            for pair in set(DEFAULT_KEEP_TOGETHER) | set(DEFAULT_CONDITIONAL_KEEP)
        }
    except Exception:
        _keep_pairs = set()

    for display, gid, entry in core:
        if int(getattr(entry, "specificity", 0) or 0) == 0 and any(
            oid != gid
            and _entry_family(other) == _entry_family(entry)
            and int(getattr(other, "specificity", 0) or 0) > 0
            and _is_ancestor(gid, oid, vocab)
            and "|".join(sorted((gid, oid))) not in _keep_pairs
            for _, oid, other in core
        ):
            violations.add("ROOT_WITH_SPECIFIC_FAMILY")
        if any(
            oid != gid
            and _is_ancestor(gid, oid, vocab)
            and "|".join(sorted((gid, oid))) not in _keep_pairs
            for _, oid, _ in core
        ):
            violations.add("ANCESTOR_WITH_CHILD")
        for rid in getattr(entry, "redundant_with", ()) or ():
            if rid != gid and rid in present:
                violations.add("DECLARED_REDUNDANT")

    # Marker/flag agreement.
    has_cover = any(m.casefold() == "cover" for m in markers)
    has_live = any(m.casefold() == "live" for m in markers)
    has_acoustic = any(m.casefold() in ("acoustic", "unplugged") for m in markers)
    if has_cover != _truthy(_get(row, "is_cover")):
        violations.add("COVER_MARKER_FLAG_MISMATCH")
    if has_live != _truthy(_get(row, "is_live")):
        violations.add("LIVE_MARKER_FLAG_MISMATCH")
    if has_acoustic != _truthy(_get(row, "is_acoustic")):
        violations.add("ACOUSTIC_MARKER_FLAG_MISMATCH")
    version_class = str(_get(row, "version_class") or "").strip().casefold()
    if version_class == "live" and not _truthy(_get(row, "is_live")):
        violations.add("LIVE_VERSION_CLASS_MISMATCH")
    if _truthy(_get(row, "is_live")) and version_class and version_class != "live":
        violations.add("LIVE_VERSION_CLASS_MISMATCH")

    # Soundtrack marker only with a release-type or album-title confirmation.
    if any(m.casefold() == "soundtrack" for m in markers):
        state = _album_state(row)
        types = [t.casefold() for t in _row_release_types(row)]
        title = f"{_get(row, 'title') or ''} {state.get('album_title') or ''}"
        confirmed = "soundtrack" in types or "soundtrack" in title.casefold() or bool(
            re.search(r"\bOST\b", title, re.IGNORECASE)
        )
        if not confirmed:
            violations.add("UNCONFIRMED_SOUNDTRACK_MARKER")

    # Provenance is mandatory whenever any genre exists.
    if tokens:
        source = str(_get(row, "genre_source") or "").strip().casefold()
        if source not in ("popularr_generated", "user_manual"):
            violations.add("GENRE_SOURCE_MISSING")
        groups = _get(row, "genre_source_groups")
        if isinstance(groups, str):
            try:
                import json

                groups = json.loads(groups)
            except Exception:
                groups = {}
        if not isinstance(groups, Mapping) or not groups:
            violations.add("GENRE_SOURCE_GROUPS_MISSING")
        else:
            keys = {str(k).casefold() for k in groups}
            for token in tokens:
                display, gid = _canonical_display(vocab, token)
                if (display or token).casefold() not in keys and gid.casefold() not in keys:
                    violations.add("GENRE_SOURCE_GROUPS_MISSING")
                    break

    return sorted(violations)


def render_genre_output(genres: Iterable[str]) -> str:
    return ", ".join(str(g).strip() for g in genres or () if str(g or "").strip())


# ---------------------------------------------------------------------------
# Unmapped-value recorder (reporting / diagnostics)
# ---------------------------------------------------------------------------

_UNMAPPED_COUNTS: dict[str, int] = {}
_UNMAPPED_LOCK = None


def reset_unmapped_values() -> None:
    global _UNMAPPED_LOCK
    import threading

    if _UNMAPPED_LOCK is None:
        _UNMAPPED_LOCK = threading.Lock()
    with _UNMAPPED_LOCK:
        _UNMAPPED_COUNTS.clear()


def record_unmapped_values(values: Iterable[Any]) -> None:
    if _UNMAPPED_LOCK is None:
        return
    with _UNMAPPED_LOCK:
        for value in values or ():
            text = str(value or "").strip()
            if text:
                _UNMAPPED_COUNTS[text] = _UNMAPPED_COUNTS.get(text, 0) + 1


def unmapped_value_counts() -> dict[str, int]:
    if _UNMAPPED_LOCK is None:
        return {}
    with _UNMAPPED_LOCK:
        return dict(_UNMAPPED_COUNTS)


#: Memo of ``(token, kind)`` per (vocabulary identity, raw provider value) for
#: the unmapped-values diagnostic. Provider values repeat heavily across the
#: library, and split+classify is the expensive part of the report column.
_UNMAPPED_TOKEN_CACHE: dict[tuple[int, str], tuple[tuple[str, str], ...]] = {}
_UNMAPPED_TOKEN_CACHE_LIMIT = 8192


def _unmapped_tokens(raw: Any, vocab: Vocabulary, splitter: Any) -> tuple[tuple[str, str], ...]:
    key = (id(vocab), str(raw))
    cached = _UNMAPPED_TOKEN_CACHE.get(key)
    if cached is not None:
        return cached
    parts = splitter(raw) if splitter else [raw]
    out = tuple((str(token), vocab.classify(token).kind) for token in parts)
    if len(_UNMAPPED_TOKEN_CACHE) >= _UNMAPPED_TOKEN_CACHE_LIMIT:
        _UNMAPPED_TOKEN_CACHE.clear()
    _UNMAPPED_TOKEN_CACHE[key] = out
    return out


def unmapped_values_for_row(row: Any, *, vocab: Vocabulary | None = None) -> dict[str, int]:
    """Unknown/noise source tokens on a row that would not resolve to a genre.

    ⚠️ SPLIT BEFORE CLASSIFYING — THE PIPELINE DOES.

    Provider values are compound strings: "alternative/indie rock",
    "Funk / Soul", "Folk, World, & Country", "rock/goth rock". The pipeline
    splits every raw value with ``split_genre_value`` before classifying (so
    "alternative/indie rock" becomes Alternative Rock + Indie Rock and the
    "& Country" fragment is dropped). This diagnostic used to classify the RAW
    value instead, so it reported ~14,500 values as "unmapped" that the
    pipeline actually resolves — and reported split leftovers ("& Country")
    that never reach the output. Mirroring the split leaves only tokens that
    are genuinely lost.
    """
    vocab = vocab or get_vocabulary()
    try:
        from services.enrichment.genre_normalization import split_genre_value
    except Exception:
        split_genre_value = None
    counts: dict[str, int] = {}
    for source, column in (
        ("musicbrainz", "musicbrainz_genres"),
        ("discogs", "discogs_genres"),
        ("listenbrainz", "listenbrainz_genres"),
        ("wikidata", "wikidata_genres"),
        ("audiodb", "audiodb_genres"),
        ("essentia", "essentia_genres"),
        ("genres", "genres"),
    ):
        del source
        for raw in _as_list(_get(row, column)):
            for token, kind in _unmapped_tokens(raw, vocab, split_genre_value):
                # A mood/geography/attribute is not "unmapped" if the vocabulary
                # recognised it; only genuinely unknown/noise values are reportable.
                if kind in (KIND_UNKNOWN, KIND_JUNK):
                    counts[token] = counts.get(token, 0) + 1
    return counts


def render_unmapped_cell(row: Any, *, vocab: Vocabulary | None = None) -> str:
    counts = unmapped_values_for_row(row, vocab=vocab)
    return "; ".join(
        f"{value} ({count})" for value, count in sorted(counts.items())
    )

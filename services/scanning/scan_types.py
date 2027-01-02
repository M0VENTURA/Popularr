"""Canonical scan-type registry.

One place defines every scan/maintenance progress key, its display label,
runtime-registry key, whether it participates in the popularity-family lock,
and whether it can be explicitly stopped. Writers, progress aggregation, stop
routes, safe-shutdown, background MusicBrainz gating and UI labels should all
consult this registry instead of maintaining parallel literals.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ScanTypeSpec:
    scan_type: str
    label: str
    runtime_key: str | None = None
    stoppable: bool = True
    popularity_family: bool = False
    progress_visible: bool = True
    #: Mutual-exclusion family for the DB-backed scan lease.
    lock_key: str = "global"


_SPECS: tuple[ScanTypeSpec, ...] = (
    ScanTypeSpec("full_scan", "All Scan", "popularity", True, True),
    # The legacy library scan reads/writes the key "library" (the historical
    # writer path had no _progress.json suffix). Keep it canonical; the old
    # "library_scan" spelling is an alias, not a second row.
    ScanTypeSpec("library", "Library Scan", "library", True, True),
    ScanTypeSpec("navidrome_scan", "Navidrome Import", "navidrome", True, False, lock_key="navidrome"),
    ScanTypeSpec("popularity_scan", "Popularity Scan", "popularity", True, True),
    ScanTypeSpec("metadata_lookup_scan", "Metadata Scan", "popularity", True, True),
    ScanTypeSpec("genre_scan", "Genre Scan", "popularity", True, True),
    ScanTypeSpec("singles_scan", "Singles Scan", "singles", True, True),
    ScanTypeSpec("finalise_scan", "Finalise Scan", "popularity", True, True),
    # ⭐ Essentia has its OWN lease (lock_key="essentia"), so it can run
    # alongside a popularity/full scan — it touches only the Essentia columns
    # and never the MusicBrainz budget. Same separate-lease pattern as
    # navidrome_scan. Two Essentia runs still exclude each other.
    ScanTypeSpec("essentia_mood_scan", "Essentia Mood Scan", "essentia_mood", True, False, lock_key="essentia"),
    ScanTypeSpec("combined_scan", "Combined Scan", "combined", True, False),
    ScanTypeSpec("missing_releases_scan", "Missing Releases", "missing_releases", True, False),
    ScanTypeSpec("mp3_import", "MP3 Import", "mp3_import", True, False),
    ScanTypeSpec("genre_playlist_resync", "Genre/Playlist Resync", None, False, False),
    ScanTypeSpec("genre_playlist_resync_preview", "Genre/Playlist Preview", None, False, False),
    ScanTypeSpec("star_resync", "Star Rating Resync", None, False, False),
    ScanTypeSpec("rating_v2_preview", "Rating V2 Preview", None, False, False),
    ScanTypeSpec("rating_v2_apply", "Rating V2 Apply", None, False, False),
)

SCAN_SPECS: dict[str, ScanTypeSpec] = {spec.scan_type: spec for spec in _SPECS}

#: Historical/display spellings that must resolve to a canonical row.
SCAN_ALIASES: dict[str, str] = {
    "library_scan": "library",
    "metadata_scan": "metadata_lookup_scan",
    "full": "full_scan",
}

SCAN_TYPE_ORDER: tuple[str, ...] = tuple(spec.scan_type for spec in _SPECS)
PROGRESS_SCAN_TYPES: tuple[str, ...] = tuple(
    spec.scan_type for spec in _SPECS if spec.progress_visible
)
POPULARITY_FAMILY: frozenset[str] = frozenset(
    spec.scan_type for spec in _SPECS if spec.popularity_family
)
STOPPABLE_SCAN_TYPES: frozenset[str] = frozenset(
    spec.scan_type for spec in _SPECS if spec.stoppable
)
SCAN_LABELS: dict[str, str] = {spec.scan_type: spec.label for spec in _SPECS}


def canonical_scan_type(scan_type: str | None, default: str = "library") -> str:
    raw = str(scan_type or "").strip().lower()
    if not raw:
        return default
    return SCAN_ALIASES.get(raw, raw)


def scan_spec(scan_type: str | None) -> ScanTypeSpec | None:
    return SCAN_SPECS.get(canonical_scan_type(scan_type))


def scan_label(scan_type: str | None) -> str:
    key = canonical_scan_type(scan_type, "")
    spec = SCAN_SPECS.get(key)
    return spec.label if spec else (key or "Scan")


def runtime_key_for(scan_type: str | None) -> str | None:
    spec = scan_spec(scan_type)
    return spec.runtime_key if spec else None


def is_stoppable_scan(scan_type: str | None) -> bool:
    spec = scan_spec(scan_type)
    return bool(spec and spec.stoppable)


def is_popularity_family(scan_type: str | None) -> bool:
    return canonical_scan_type(scan_type) in POPULARITY_FAMILY


def stoppable_scan_types() -> set[str]:
    return set(STOPPABLE_SCAN_TYPES)


def lock_key_for(scan_type: str | None) -> str:
    """Scan-family lease key for a scan type (``global`` or ``navidrome``)."""
    spec = scan_spec(scan_type)
    return spec.lock_key if spec else "global"


#: Session-label aliases: route/mode spellings that are not progress row keys
#: but should still resolve to a canonical stoppable session type.
_SESSION_SCAN_ALIASES: dict[str, str] = {
    "all": "full_scan",
    "full": "full_scan",
    "force": "full_scan",
    "artist": "full_scan",
    "popularity": "popularity_scan",
    "metadata": "metadata_lookup_scan",
    "genres": "genre_scan",
    "singles": "singles_scan",
    "singles_detection": "singles_scan",
    "navidrome": "navidrome_scan",
    "essentia_mood": "essentia_mood_scan",
    "mood": "essentia_mood_scan",
    "mp3": "mp3_import",
}


def session_scan_type_for(scan_type: str | None) -> str:
    """Canonical scan type used to label a scan session (and match stops)."""
    raw = canonical_scan_type(scan_type, "full_scan")
    return _SESSION_SCAN_ALIASES.get(raw, raw)

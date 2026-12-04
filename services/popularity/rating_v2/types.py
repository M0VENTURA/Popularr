"""Typed enums for Rating V2 (SPEC §1).

Strings are used in diagnostics; these enums are the single source of names so
no module invents its own spelling.
"""

from __future__ import annotations

from enum import Enum


class RatingMode(str, Enum):
    ARTIST_ALBUM = "ARTIST_ALBUM"
    VA_ABSOLUTE = "VA_ABSOLUTE"
    CANONICAL_INHERITANCE = "CANONICAL_INHERITANCE"
    VERSION_RELEASE = "VERSION_RELEASE"


class VersionClass(str, Enum):
    STUDIO = "STUDIO"
    LIVE = "LIVE"
    ACOUSTIC = "ACOUSTIC"
    REMIX = "REMIX"
    DEMO = "DEMO"
    INSTRUMENTAL = "INSTRUMENTAL"
    RADIO_EDIT = "RADIO_EDIT"
    ALTERNATE_LANGUAGE = "ALTERNATE_LANGUAGE"
    BONUS = "BONUS"


class SingleClass(str, Enum):
    CONFIRMED_ALBUM_CYCLE = "CONFIRMED_ALBUM_CYCLE"
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"
    #: A future explicit user action. Never inferred from file/Navidrome tags.
    USER = "USER"


class SingleTimingClass(str, Enum):
    PRE_ALBUM_SINGLE = "PRE_ALBUM_SINGLE"
    ALBUM_CYCLE_SINGLE = "ALBUM_CYCLE_SINGLE"
    POST_ALBUM_SINGLE = "POST_ALBUM_SINGLE"
    RETROSPECTIVE_SINGLE = "RETROSPECTIVE_SINGLE"
    POSSIBLE_MISMATCH = "POSSIBLE_MISMATCH"
    UNKNOWN = "UNKNOWN"


class AlbumTier(str, Enum):
    PEAK = "PEAK"
    SOLID = "SOLID"
    MINOR = "MINOR"
    WEAK = "WEAK"
    NOT_APPLICABLE = "NOT_APPLICABLE"


#: How the legacy single_confidence values map onto the SPEC classes. A bare
#: "user" is identity-certain; its campaign class must still be derived from
#: timing/relationship by the detector (decision 4), so it is not mapped to
#: CONFIRMED_ALBUM_CYCLE here.
LEGACY_SINGLE_CLASS_MAP: dict[str, SingleClass] = {
    "user": SingleClass.USER,
    "confirmed": SingleClass.HIGH,
    "high": SingleClass.HIGH,
    "medium": SingleClass.MEDIUM,
    "low": SingleClass.LOW,
    "": SingleClass.LOW,
}


def legacy_single_class(value: object) -> SingleClass:
    return LEGACY_SINGLE_CLASS_MAP.get(
        str(value or "").strip().casefold(), SingleClass.LOW
    )

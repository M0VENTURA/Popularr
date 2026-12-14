"""The stored genre list must obey the configured core/marker limits.

The 2026-12-14 report had 1,104 rows above `genres.selection.max_genres` (76
with more than six, up to 24). `normalize_genre_value` is the canonical clamp
used by the genre-limit repair pass.
"""

from __future__ import annotations

from services.enrichment.genre_resync_service import normalize_genre_value


def _tokens(value: str) -> list[str]:
    return [part.strip() for part in value.split(";") if part.strip()]


def test_a_24_item_legacy_blend_is_clamped_to_three_core():
    raw = "; ".join(f"Genre {i}" for i in range(1, 25))
    result = normalize_genre_value(raw, 3)
    assert len(_tokens(result)) == 3


def test_markers_are_kept_after_the_core_and_can_be_capped():
    raw = "Rock; Pop; Metal; Punk; Acoustic; Cover; Live"
    result = normalize_genre_value(raw, 3, 2)
    tokens = _tokens(result)
    assert len(tokens) == 5
    assert "Acoustic" in tokens and "Cover" in tokens
    assert "Live" not in tokens


def test_aliases_are_canonicalised():
    result = normalize_genre_value("alt rock; hip hop; heavy metal", 3)
    lowered = result.casefold()
    assert "alternative rock" in lowered
    assert "hip-hop" in lowered


def test_a_value_already_within_the_limit_is_unchanged():
    raw = "Rock; Pop; Metal"
    assert normalize_genre_value(raw, 3) == raw

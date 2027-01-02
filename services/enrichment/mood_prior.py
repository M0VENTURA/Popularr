"""Essentia mood as a LAST-RESORT family tie-break — never a genre source.

Measured on the collection report (71,244 tracks), the audio-derived mood
correlates with the genre family but never exclusively:

    mood share   metal    rock    pop    electronic
    heavy          75%     31%     6%         16%
    epic           59%     14%     6%         24%
    dark           25%     12%      -         28%
    love            8%     50%    73%         26%
    happy            -     14%    44%         23%

So ``heavy``/``epic``/``dark`` is a decent metal-vs-rock prior and
``love``/``happy`` pulls toward pop/rock/folk — but 31% of rock tracks are also
"heavy", so it can never DECIDE a family.

Rules (deliberate):

* Only an ESSENTIA analysis counts (``mood_source == "essentia"``). Mood that
  came from file tags is as reliable as the tag that wrote it.
* It only breaks a NEAR-TIE between two families (~5% score gap) — it never
  overrides a clear provider verdict, never touches specificity decisions, and
  never becomes a genre itself (moods are not genres).
"""

from __future__ import annotations

import json
from typing import Any, Iterable

#: Mood token -> families an ESSENTIA mood gives weak support to.
MOOD_FAMILY_PRIOR: dict[str, frozenset[str]] = {
    "heavy": frozenset({"metal"}),
    "epic": frozenset({"metal"}),
    "dark": frozenset({"metal", "electronic"}),
    "melodic": frozenset({"rock", "pop"}),
    "love": frozenset({"pop", "rock", "folk"}),
    "ballad": frozenset({"rock", "pop", "folk"}),
    "happy": frozenset({"pop", "folk", "rock"}),
    "relaxing": frozenset({"folk", "electronic"}),
    "meditative": frozenset({"folk", "electronic"}),
}

#: Max RELATIVE score gap for a swap: a tie-break, not an override.
TIE_MARGIN = 0.05


def parse_mood_tokens(mood: Any) -> list[str]:
    """Mood column (string / JSON list / comma list) → lowercased tokens."""
    if mood is None:
        return []
    if isinstance(mood, (list, tuple, set)):
        raw = [str(v) for v in mood]
    else:
        text = str(mood).strip()
        if not text:
            return []
        if text[0] in "[{":
            try:
                parsed = json.loads(text)
                raw = [str(v) for v in parsed] if isinstance(parsed, (list, tuple)) else [text]
            except Exception:
                raw = text.replace("[", "").replace("]", "").split(",")
        else:
            raw = text.split(",")
    out: list[str] = []
    for item in raw:
        token = str(item or "").strip().strip('"').casefold()
        if token and token not in out:
            out.append(token)
    return out


def mood_family_prior(
    mood: Any, *, mood_source: str = ""
) -> set[str]:
    """Families the mood supports — EMPTY unless the mood came from Essentia."""
    if str(mood_source or "").strip().casefold() != "essentia":
        return set()
    families: set[str] = set()
    for token in parse_mood_tokens(mood):
        families |= MOOD_FAMILY_PRIOR.get(token, frozenset())
    return families


def _family(candidate: Any) -> str:
    return str(getattr(candidate, "family", "") or getattr(candidate, "genre_id", "") or "")


def apply_mood_family_tiebreak(
    selected: list[Any],
    considered: Iterable[Any] | None,
    *,
    mood: Any,
    mood_source: str = "",
    reasons: list[dict[str, Any]] | None = None,
    margin: float = TIE_MARGIN,
) -> list[Any]:
    """Swap ONE near-tied candidate for the family an Essentia mood supports.

    No-op unless:

    * the mood is Essentia-sourced and maps to at least one family;
    * NONE of the selected genres is in a mood-supported family;
    * a non-selected candidate from a supported family exists whose score is
      within ``margin`` (relative) of the weakest selected candidate, and that
      weakest candidate's family is NOT mood-supported.
    """
    families = mood_family_prior(mood, mood_source=mood_source)
    if not families or not selected:
        return selected
    if any(_family(c) in families for c in selected):
        return selected

    best: Any = None
    for candidate in considered or ():
        if candidate is None or candidate in selected:
            continue
        if _family(candidate) not in families:
            continue
        if best is None or float(getattr(candidate, "score", 0) or 0) > float(
            getattr(best, "score", 0) or 0
        ):
            best = candidate
    if best is None:
        return selected

    weakest = min(
        selected,
        key=lambda c: (float(getattr(c, "score", 0) or 0), float(getattr(c, "confidence", 0) or 0)),
    )
    if _family(weakest) in families:
        return selected
    hi = max(float(getattr(best, "score", 0) or 0), float(getattr(weakest, "score", 0) or 0))
    lo = min(float(getattr(best, "score", 0) or 0), float(getattr(weakest, "score", 0) or 0))
    if hi <= 0 or (hi - lo) / hi > margin:
        return selected

    out = list(selected)
    out[out.index(weakest)] = best
    if reasons is not None:
        # Replace the "not selected" record for the promoted candidate.
        reasons[:] = [r for r in reasons if r.get("id") != getattr(best, "genre_id", None)]
    return out

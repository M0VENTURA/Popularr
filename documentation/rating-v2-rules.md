# Rating V2 rules added beyond the original SPEC

## `DEEP_CUT_2`

Lowers a true album deep cut from **3★ to 2★**. Before this rule the base
curve/album floor left every non-single track on a strong album at 3★ or more,
so there were no 2★ album tracks.

Eligibility (all must hold):

- `rating_v2.deep_cut_two_star.enabled` is `true` (default `true`).
- The result is not preserved, `coverage_ok` is true, and it is not VA mode or
  a single-artist compilation.
- The current computed rating is exactly **3★**.
- The track's **album percentile** is at or below
  `rating_v2.deep_cut_two_star.album_percentile_max` (default **0.15**, the
  lowest 15% of the album).
- Its single confidence is not `high` or `medium` (real singles are untouched).
- 4★/5★ tracks and preserved/user ratings are never changed.

Result token: `DEEP_CUT_2`; `v2_demotion_reason` is set to `DEEP_CUT_2` when no
earlier reason exists.

## `SHORT_TRACK_CAP`

A final safety clamp for very short tracks/interludes.

Config key: `statistics.short_track_star_cap` (documented as the V1-era setting
and reused by V2 through `get_short_track_star_cap_config`):

- `enabled` — default `true`
- `max_duration_seconds` — default **70** (tracks strictly shorter than this)
- `max_stars` — default **2**

When enabled, a track with `duration < max_duration_seconds` and a computed
rating above `max_stars` is lowered to `max_stars`; the threshold itself is not
clamped. User-manual ratings (`USER_MANUAL_RATING`) and manual user single
verdicts are protected.

Result token: `SHORT_TRACK_CAP`; `v2_demotion_reason` is set if no earlier
reason exists.

## Unrated preserved-row fallbacks

`_fill_unrated_preserved` only fills a preserved row whose existing `stars` is
0 (never overwrites an existing rating, user rating, or legacy override):

1. Catalogue percentile fallback, or
2. Absolute popularity fallback (LB percentile when an LB signal exists, else
   stored raw/final score / Last.fm listeners).

Fallback caps:

- **No LB data** (`NO_LB_DATA` or no LB signal): capped at **3★**; token
  `FALLBACK_NO_LB_CAP3`.
- With LB evidence: capped at **4★**.
- Fallbacks never award **5★** without a real 5★ route/evidence.

## Canonical-version cap

A remix or live rendition may inherit evidence/fallback popularity, but after
all promotions and the live cap it is clamped to the stars of the canonical
studio version of the same song (matched by primary artist + base title).
Token: `VERSION_CANONICAL_CAP`. A missing canonical rating leaves the version
without a cap.

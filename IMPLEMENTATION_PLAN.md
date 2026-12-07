# Popularr — Rating V2 + Genre Engine: Implementation Plan (Phase 0)

**Spec:** `SPEC.md` (Rating V2 + Genre Engine Specification)
**Status:** Phase 0 gap analysis only. No production code changed.
**Date:** 2026-12-04

---

## 1. Method

Every SPEC section was mapped onto the current repository by tracing:

- rating V1 and V2 entry points and their config;
- single detection and its persisted fields;
- provider clients and genre aggregation/resolution;
- schema (`db/schema.py`, `db/models.py`, migrations);
- playlist builders and the scan/finalise boundary;
- file-tag and Navidrome import/sync paths.

Status legend: **IMPLEMENTED** (meets the spec), **PARTIAL** (exists but
missing required fields/semantics), **MISSING**, **OBSOLETE** (V1 code to
retire or keep unreachable), **CONFLICT** (repo behaviour disagrees with the
spec default).

---

## 2. Current architecture (where the spec lands)

| Area | Existing modules |
|---|---|
| Rating V2 engine | `services/popularity/rating_v2/{engine,config,service,jobs,report_service}.py` |
| Rating V1 (now unreachable) | `services/popularity/stages/finalise_stage.py` (`_assign_stars`, `post_album_star_ratings`), `services/popularity/scan_stage_runner.py`, `services/popularity/star_resync_service.py` |
| Single detection | `services/enrichment/single_detection_service.py`, `single_detection_context_service.py` |
| Providers | `api_clients/{musicbrainz,listenbrainz,discogs,...}.py`, `services/enrichment/*` |
| Genre engine | `services/enrichment/{genre_selection,genre_aggregation_service,genre_normalization,genre_vocabulary,genre_gates,genre_sources,genre_resync_service}.py` |
| Identity | `services/scanning/metadata_extractor.py`, `services/popularity/rating_v2/engine.py` (`canonical_key`, `album_key`, `choose_canonical`), tracks columns `recording_mbid`, `musicbrainz_*` |
| Schema | `db/schema.py`, `db/models.py`, `migrations/versions/` |
| Playlists | `services/popularity/stages/finalise_stage.py`, `services/playlists/*` |
| File tags / Navidrome | `services/metadata/tag_file_service.py`, `api_clients/navidrome.py`, `services/scanning/navidrome_import.py` |

---

## 3. Configuration mapping

The spec names differ from the repository's current keys in several places.
Phase 1 should introduce typed aliases and migrate, not duplicate.

| Spec key | Current key | Status |
|---|---|---|
| `rating_v2.enabled: true` | forced `True` in `rating_v2/config.py`; UI toggle removed | CONFLICT (repo is stronger: V1 unusable) |
| `listenbrainz.listens_weight/users_weight/transform` | `signal.listens_weight/users_weight/transform` | PARTIAL (rename) |
| `listenbrainz.reliability.*` | — | MISSING |
| `age_normalisation.minimum_cohort_tracks: 100` | `age_normalisation.minimum_tracks: 100` | PARTIAL (rename) |
| `catalogue.reliability_k: 12` | — | MISSING (no shrinkage) |
| `catalogue.minimum_tracks_for_catalogue_only_5star: 8` | `coverage.minimum_catalogue_tracks` | PARTIAL (verify default 8) |
| `scoring.catalogue_weight/album_weight` | `scoring.catalogue_weight/album_weight` | IMPLEMENTED |
| `coverage.minimum_album_lb_coverage/artist/album_tracks` | `coverage.album_min/artist_min/album_tracks_min` | PARTIAL (rename) |
| `five_star.catalogue_standout_min` | same | IMPLEMENTED |
| `five_star.single_catalogue_min: 0.70` | `five_star.high_single_catalogue_min` | PARTIAL (rename) |
| `five_star.album_standout_*`, `weak_album_catalogue_min` | same names | IMPLEMENTED |
| `five_star.normal_album_slots/peak_album_slots` | `five_star.slots_normal/slots_peak` | PARTIAL (rename) |
| `five_star.fill_unused_slots` | `five_star.fill_slots` | PARTIAL (rename; default false) |
| `four_star.catalogue_min/album_min` | same | IMPLEMENTED |
| `album_upper_tier.bands[].max_4plus` | `upper_tier_limits.track_bands[].max_4plus` | IMPLEMENTED (values match) |
| `album_upper_tier.bands[].max_high_single_extra` | `track_bands[].single_exceptions` | PARTIAL (rename) |
| `album_upper_tier.large_album_ratio/absolute_max/high_single_extra` | `large_album_ratio/large_album_maximum/single_exceptions` | PARTIAL (rename) |
| `deep_cut_displacement.*` | — | MISSING |
| `single_timing.*` | — | MISSING |
| `single_evidence.*` | partial hard-coded weights in detector | PARTIAL |
| `single_confidence.*` | detector uses `zscore_high/medium` + source levels | PARTIAL |
| `rating_confidence.*` | — | MISSING |
| `hysteresis.*` | — | MISSING |
| `live.hard_max_stars/star_penalty` | `live.max_stars/star_penalty` | PARTIAL (rename) |
| `various_artists.star_*_min_score` | `various_artists.stars_*_min_absolute` equivalents | PARTIAL (verify names) |
| `essential.min_stars/max_tracks` | `rating_v2.essential.min_stars/max_tracks` | IMPLEMENTED |
| `genre_engine.max_core_genres: 3` | `genres.selection.candidate_clamp.final_core_genres: 3` | IMPLEMENTED |
| `genre_engine.providers.*` | `genres.selection.source_weights` + `genre_sources` allowlist | PARTIAL (lastfm removed, navidrome 0) |
| `genre_engine.evidence_level_weights` | `entity_weights` | IMPLEMENTED |
| `genre_engine.hierarchy.child_protection_ratio: 0.70` | `minimum_child_score_ratio: 0.70` | IMPLEMENTED |
| `genre_engine.hierarchy.parent_support_multiplier: 0.35` | `parent_support_compatibility: 0.35` | IMPLEMENTED |
| `genre_engine.family_change.ambiguity_delta: 0.05` | — | MISSING |
| `genre_engine.family_change.require_exact_recording_for_major_change` | `dominant_family_change.require_exact_recording_match` | PARTIAL (rename) |
| `genre_engine.candidate_clamp.canonical_candidates_max: 12` | `candidate_clamp.canonical_genres_total: 12` | IMPLEMENTED |

**Recommendation:** Phase 1 adds a normaliser that accepts BOTH the spec keys and
the current keys (spec wins), plus one migration of `config.yaml`. Do not keep
two live names in SCHEMA.

---

## 4. Section-by-section gap analysis

### 4.1 Identity and rating modes (§1, §7, §9, §19, §20)

- **Identity model (§1.2):** PARTIAL.
  - `recording_mbid` exists and is used for version-sensitive matching.
  - No persisted `canonical_song_id` or `recording_id`; the engine computes an
    in-memory `canonical_key`/`album_key` only.
  - Version classes are inferred by `version_kind()` (live/acoustic/remix/...)
    but not stored as a typed enum.
- **Core album boundaries (§9):** PARTIAL. `_album_core()` and `is_protected_version()`
  exist; `is_core_track`, `version_class`, `disc_role`, `core_album_id` are not
  persisted.
- **Canonical catalogue population (§7):** PARTIAL. Compilations/duplicates are
  excluded from album groups, but there is no canonical-observation dedupe for
  greatest-hits / remaster / deluxe / VA copies across albums.
- **Canonical inheritance (§20):** PARTIAL. Compilation handling exists in the
  engine, but there is no explicit `CANONICAL_INHERITANCE` mode or persisted
  `compilation_rating <= canonical_rating` guarantee.
- **Rating modes (§1.3):** MISSING as a typed enum. Behaviour is implicit
  (`va_mode`, `single_artist_compilation`, album groups).

### 4.2 ListenBrainz and age normalisation (§5, §6, §8)

- **LB signal (§5.1):** IMPLEMENTED (`lb_signal`, weights 0.70/0.30, `log1p`).
- **Reliability classes (§5.2):** MISSING. No FULL/PARTIAL/LOW classification or
  shrinkage for low samples.
- **Missing states (§5.3):** PARTIAL. `NO_LB_DATA`, `LOW_LB_COVERAGE`,
  `LB_VERSION_COLLISION`, `UNRESOLVED_RECORDING` exist as diagnostics; no
  persisted `LOW_LB_SAMPLE`.
- **Age cohorts (§6):** IMPLEMENTED (`age_normalisation`, rolling cohort median,
  `v2_age_cohort_median/label`), but `age_cohort_id`/`version` are not stored.
- **Catalogue shrinkage (§8):** MISSING. Percentiles are measured, not shrunk by
  `size/(size+12)`, and no `<8 observations` 5★ block is explicit.

### 4.3 Album percentile, strength, tiers (§10, §11)

- IMPLEMENTED: album percentile, coverage gate, album strength, tiers
  PEAK/SOLID/MINOR/WEAK, `v2_album_*` diagnostics.
- PARTIAL: `album_percentile_status = PARTIAL` is not a persisted state; coverage
  partial lowers confidence only via `coverage_ok`.

### 4.4 Single detection (§12)

- PARTIAL: detector produces `single_confidence` (high/medium/low/user) and
  `single_status`; MusicBrainz release-group Single, Discogs, video and release
  date evidence exist.
- MISSING: two independent dimensions (`single_identity_confidence`,
  `single_campaign_confidence`), `single_timing_class`, evidence-score table
  from §12.2, campaign strength multipliers, and the four classes
  CONFIRMED_ALBUM_CYCLE/HIGH/MEDIUM/LOW.
- CONFLICT: current class names (`high/medium/low/user/confirmed`) must be
  mapped to the spec classes; `confirmed` is now recognised by the engine but
  the detector never emits it.

### 4.5 5★ / 4★ / caps / displacement (§13–§17)

- 5★ routes (§13): IMPLEMENTED (catalogue ≥0.90, strong single + cat ≥0.70,
  album standout ≥0.80 + cat ≥0.70; weak-album stricter).
- Per-album 5★ ceiling (§14): IMPLEMENTED and size-aware (1-2/3-5/6-8/9-12/
  13-16/17-20/21+), but the spec table starts at 3 tracks and uses
  `normal_album_slots/peak_album_slots`; repo added a 1–2 band. CONFLICT on
  1–2-track releases.
- 4★ (§15): IMPLEMENTED (cat ≥0.60 AND album ≥0.60; strong-single candidate;
  medium is a 4★ candidate with no exception).
- Album saturation (§16): IMPLEMENTED (same band values, per-size extra slots,
  medium gets none).
- Deep-cut displacement (§17): MISSING. No +0.15 catalogue/album displacement
  rule between a strong non-single and a weak 4★ single; no persisted reason.

### 4.6 Version rules (§19)

- IMPLEMENTED: version-sensitive LB matching, MBID recording identity,
  `LB_VERSION_COLLISION`, live penalty/hard cap applied last.
- PARTIAL: version classes are inferred strings, not typed/persisted.
- CONFLICT: spec says `LIVE hard maximum = 4★`; repo has
  `live.canonical_live_allows_unlimited` for live-only originals. The spec's
  wording does not carve that exception out; needs confirmation.

### 4.7 VA and compilations (§20, §21)

- IMPLEMENTED: VA absolute mode with null catalogue/album fields, 90/70/40/15
  star map, HIGH→5★ with sanity gate, MEDIUM→4★, no album caps.
- PARTIAL: no typed `VA_ABSOLUTE` mode; `catalogue_identity`/`album_tier` are
  nulled in diagnostics but may still be computed earlier.
- PARTIAL: soundtrack/radio-edit canonical evidence inheritance is implicit.
- MISSING: explicit `compilation_rating <= canonical_rating` assertion and
  duplicate Essential position suppression.

### 4.8 Confidence, hysteresis, migration (§22, §23, §39)

- Rating confidence (§22): MISSING (no 5-component 0-1 score, no bands, no
  delta-based application gate).
- Hysteresis (§23): MISSING (no promote/retain thresholds, no V1→V2 vs V2→V2
  distinction).
- Migration provenance (§39): PARTIAL. `rating_source`, `rating_engine_version`,
  `rating_migration_id`, `previous_stars` exist; no `PRESERVED_NO_DATA` /
  `CANONICAL_INHERITED` states beyond current diagnostics.

### 4.9 Essential and playlists (§24, §36)

- Essential eligibility/order (§24): IMPLEMENTED in `_sync_essential_playlist`
  (≥4★, max 50, V2 ordering: catalogue percentile → stars → album percentile →
  adjusted score → LB users → id), dedupe by title/album (not yet canonical
  song id).
- Commit-first playlist rebuild (§36): PARTIAL. V2 apply commits stars then
  rebuilds generated playlists; scan finalise rebuilds after commits. There is
  no single orchestrator enforcing the full 11-step sequence, and
  `playlists_included_in` regeneration needs an audit.

### 4.10 Genre engine (§25–§35)

- Provider allowlist and weights (§25): IMPLEMENTED (MB, LB, Wikidata, Discogs,
  AudioDB; Last.fm removed; Navidrome 0).
- Generated Navidrome feedback (§26): IMPLEMENTED (allowlist + zero weight +
  existing-genre tie-break only).
- Pipeline precedence (§27): PARTIAL. Classification → canonicalisation →
  aggregation → parent support → hybrid rescue → specificity protection →
  family guard → clamp → 3 core → markers exist, but the exact stage order and
  `GENRE_AMBIGUOUS` emission are not one documented pipeline.
- Core vs attributes (§28): IMPLEMENTED (`split_markers`, max 3 core, markers
  appended). `Soundtrack`/`Comedy` are treated as genres by the vocabulary, not
  attributes; CONFLICT.
- Specific-child protection (§29): IMPLEMENTED
  (`minimum_child_score_ratio 0.70`, rescue with track/album evidence).
- Parent support (§30): IMPLEMENTED (asymmetric 0.35, no child→parent).
- Hybrid rescue (§31): IMPLEMENTED (specific-evidence rescue replaces
  components; requires corroboration for single-group children).
- Family-change guard (§32): PARTIAL. Truthful gate exists (exact recording +
  2 groups + score margin), but `GENRE_AMBIGUOUS` / ambiguity `<=0.05` for first
  scans is MISSING.
- Deterministic tie-breakers (§33): PARTIAL. Score/specificity/existing epsilon
  are deterministic; no explicit source-group/specificity/vocabulary-priority
  tuple documented as the one tie-break.
- VA genre inference (§34): IMPLEMENTED in spirit (own sources first, artist
  fallback, album blend limited); weights `track 1.0 / compilation_album 0.15 /
  track_artist 0.25` from the earlier report are NOT yet explicit config.
- Suppression regression set (§35): PARTIAL. Several synthetic tests exist;
  no frozen fixture suite for the named artists.

### 4.11 Diagnostics, hashes, invariants, fixtures (§37, §38, §40, §41)

- Rating diagnostics (§37.1): PARTIAL. ~20 `v2_*` columns exist; missing
  `rating_config_version`, `rating_mode`, `canonical_song_id`, `recording_id`,
  `lb_sample_confidence`, `age_cohort_id/version`, `shrunk_catalogue_percentile`,
  `album_percentile_status`, `single_identity_confidence`,
  `single_campaign_confidence`, `single_confidence_class`,
  `single_timing_class`, `single_match_type`, `single_release_date`,
  `five_star_candidate`, `upper_tier_rank`, `single_cap_exception`,
  `version_class`, `version_collision`, `rating_confidence`,
  `rating_input_hash`, `provider_snapshot_at`.
- Genre diagnostics (§37.2): PARTIAL. Candidate provenance/removal records exist
  in memory and the export; no per-candidate persisted table.
- Input hashes (§38): MISSING for both rating and genre.
- Invariant report (§40): MISSING. Individual tests exist for several
  invariants, but no machine-readable catalogue report or cutover gate.
- Frozen fixtures (§41): MISSING. Tests use synthetic rows; no frozen provider
  snapshots.

---

## 5. Data model / migrations required (Phase 1)

1. `tracks` (or a new `track_identity` table):
   - `canonical_song_id`, `recording_id`, `version_class`, `disc_role`,
     `core_album_id`, `is_core_track`.
2. Single evidence:
   - `single_identity_confidence`, `single_campaign_confidence`,
     `single_confidence_class`, `single_timing_class`, `single_match_type`,
     `single_release_date`, `single_sources` (exists).
3. Rating diagnostics:
   - `rating_engine_version` (exists), `rating_config_version`, `rating_mode`,
     `lb_sample_confidence`, `age_cohort_id`, `age_cohort_version`,
     `shrunk_catalogue_percentile`, `album_percentile_status`,
     `five_star_candidate`, `upper_tier_rank`, `single_cap_exception`,
     `version_collision`, `rating_confidence`, `rating_input_hash`,
     `provider_snapshot_at`.
4. Genre diagnostics:
   - either a `genre_candidate_diagnostics` table (track_id, candidate fields,
     scores, selected_position, rejection_reason) or JSONB on `tracks`.
5. `rating_input_hash` / `genre_input_hash` columns + indexes.
6. `previous_stars`, `rating_migration_id` already exist (migration 045).
7. `rating_v2_progress` exists (migration 046).

All migrations preview-first, reversible, backfillable.

---

## 6. Phased implementation

### Phase 1 — Schema, config, identity (no rating behaviour change)
- Typed enums (`RatingMode`, `VersionClass`, single classes/timing).
- Spec config aliases + one-time key migration; expose in Config UI.
- Identity resolution/persistence: `canonical_song_id`, `recording_id`,
  `version_class`, `core_album_id`, `is_core_track`.
- Core-album membership and canonical catalogue population dedupe.
- Input hashes (`rating_input_hash`, `genre_input_hash`).
- Diagnostic columns/tables.
- Tests: identity resolution, version classes, core membership, hash stability.

### Phase 2 — Rating engine V2
- LB reliability classes + shrinkage; catalogue `<8` 5★ block.
- Canonical catalogue population for percentiles (no duplicate observations).
- Single identity/campaign/timing evidence and confidence classes.
- Rating-mode selection (ARTIST_ALBUM, VA_ABSOLUTE, CANONICAL_INHERITANCE,
  VERSION_RELEASE).
- 5★ allocation/caps/extra slot aligned to spec names.
- Deep-cut displacement.
- Version caps last; confidence gate; hysteresis (V2→V2 only).
- V1→V2 comparison export and hard-invariant tests.
- Stop and report.

### Phase 3 — Genre engine
- One documented pipeline in spec order.
- `GENRE_AMBIGUOUS` and family ambiguity delta.
- Explicit VA genre weights; Soundtrack/Comedy attribute handling.
- Deterministic tie-break tuple; candidate clamp in the documented position.
- Persisted candidate diagnostics and genre hashes.
- Frozen-fixture regression set.
- Stop and report.

### Phase 4 — Playlists
- Commit-first orchestrator; reload after commit.
- Canonical-song dedupe; ≥4★ eligibility; deterministic membership.
- `playlists_included_in` rebuilt from actual final membership.
- Playlist invariant report.
- Stop and report.

### Phase 5 — Migration and production validation
- Rollback snapshot; dry-run migration; catalogue delta report.
- Confidence-based application gate; invariant report; blocked cutover on
  non-zero hard invariants; rollback verification.

---

## 7. Hard-invariant coverage (current)

| # | Invariant | Current coverage |
|---|---|---|
| 1 | Missing LB ≠ zero | PARTIAL (`NO_LB_DATA` preserved; verify all paths) |
| 2 | Featured artist catalogue fragmentation | MISSING (test) |
| 3 | MEDIUM never 5★ alone | IMPLEMENTED + tests |
| 4 | CONFIRMED/HIGH below 4★ requires reason | PARTIAL (`HIGH_SINGLE_FLOOR`; reason persisted?) |
| 5 | LIVE ≤ 4★ | IMPLEMENTED + tests (except canonical-live exception) |
| 6 | VA never uses catalogue percentile | PARTIAL (diagnostics null; assert not computed) |
| 7 | Compilation ≤ canonical | MISSING assertion |
| 8 | Compilations do not duplicate catalogue observations | PARTIAL (album grouping; no cross-album dedupe) |
| 9 | Bonus/live/remix do not change core caps | PARTIAL (`_album_core`) |
| 10 | Single extra changes only 4★+ cap | IMPLEMENTED + tests |
| 11 | Version caps after everything | IMPLEMENTED + tests |
| 12 | Generated Navidrome genre weight 0 | IMPLEMENTED + tests |
| 13 | No raw clamp before canonicalisation | IMPLEMENTED (raw cap is values-per-source before classification; verify ordering) |
| 14 | Specific child/hybrid survives | IMPLEMENTED + tests |
| 15 | Essential ≥ 4★ | IMPLEMENTED |
| 16 | No provisional playlist membership | PARTIAL (verify orchestration) |
| 17 | Same hash/version ⇒ same result | MISSING (no hashes) |
| 18 | No default USER_MANUAL_OVERRIDE | IMPLEMENTED (`rating_source=user` only) |

---

## 8. Conflicts / ambiguities requiring a decision

### Resolved (Phase 0 blocker decisions)

1. **`rating_v2.enabled`:** kept as a deprecated no-op for one schema version;
   `false` never activates V1. Implemented: config forces `True`.
2. **1–2 track releases:** explicit bands — 1 track: `max_4plus=1`, extra 0;
   2 tracks: `max_4plus=2`, extra 0. Implemented in defaults.
3. **`canonical_live_allows_unlimited`:** deprecated/disabled; LIVE hard max is
   universally 4★. Implemented: forced `False`.
4. **`user` single source:** does NOT map to `CONFIRMED_ALBUM_CYCLE`. Identity
   confidence = 1.0; campaign class still derives from timing/relationship.
   Implemented in the enum mapping; detector wiring is Phase 2.
5. **Soundtrack / Comedy:** become markers/context attributes, not core genre
   slots. `Film Score` / `Comedy Rock` remain genres. Phase 3.
6. **Configuration naming:** SPEC keys canonical; repo keys remain legacy
   aliases for one schema version; canonical wins; emit migration reporting.
   Implemented as aliases in rating V2 and genre selection config.
7. **Genre limits:** `canonical_candidates_max=12` after canonicalisation,
   `scored_selection_pool_max=6` after hierarchy/hybrid/family resolution,
   `max_core_genres=3` final. Existing keys map unchanged.
8. **`age_normalisation.minimum_tracks`:** renamed/aliased to
   `minimum_cohort_tracks` (default 100). Implemented.
9. **Legacy provenance:** no backfill to `USER_MANUAL_OVERRIDE`; unknown legacy
   ratings are `LEGACY_POPULARR_V1`. Already true.

### Additional implementation rule adopted
Where existing code already satisfies the SPEC behaviour, preserve it and do
not refactor it merely to mirror SPEC structure. Smallest behavioural change.

### Remaining ambiguities (carry into later phases)
- Exact mapping of `user` campaign class when timing is unknown.
- Whether `Film Score`/`Comedy Rock` are the only musical exceptions to the
  marker reclassification.
- How `POSSIBLE_MISMATCH` should present in the UI (blocked vs provisional).

## 8b. Phase 1 status (implemented)

- `services/popularity/rating_v2/types.py`: `RatingMode`, `VersionClass`,
  `SingleClass`, `SingleTimingClass`, `AlbumTier`, legacy mapping.
- `services/popularity/rating_v2/identity.py`: deterministic
  `canonical_song_id`, `recording_id`, `version_class`, `core_album_id`,
  `is_core_track`, core-album dedupe, `rating_input_hash`, `genre_input_hash`,
  `config_version`.
- Schema/migration 047: identity columns, single identity/campaign/timing
  fields, rating diagnostics, input hashes.
- Config: SPEC §2 typed blocks added; canonical aliases (listenbrainz→signal,
  age cohort, five-star names, coverage, album_upper_tier, live, VA thresholds);
  genre_engine→genres.selection aliases; canonical wins.
- Live exception disabled; 1/2-track bands split.
- Tests: `tests/test_phase1_identity_and_aliases.py` (identity, hashes, aliases,
  bands, live, genre aliases).

Not yet wired (Phase 2): persisting identity/hash columns during scan/rate,
writing the new diagnostics, detector identity/campaign confidence, coverage of
the canonical catalogue population, and UI exposure of the SPEC key names.


1. **`rating_v2.enabled`:** the spec keeps it; the repo just removed it and
   forces V2 (V1 unusable). Recommendation: accept the spec key as a
   deprecated no-op that must be `true`, or document the forced behaviour.
2. **1–2-track albums:** the spec band table starts at 3 tracks; the repo has a
   1–2 band (1× 5★, 1× 4★+). Confirm which wins.
3. **LIVE canonical originals:** the spec says a final LIVE recording never
   exceeds 4★; the repo has `canonical_live_allows_unlimited` for live-only
   originals. Confirm the exception is intended.
4. **Single class names:** spec `CONFIRMED_ALBUM_CYCLE/HIGH/MEDIUM/LOW` vs repo
   `confirmed/high/medium/low/user`. Confirm mapping (`user` likely → CONFIRMED).
5. **Soundtrack/Comedy:** spec lists them as attributes/markers; the current
   vocabulary treats them as genres with scope confirmation. Confirm
   reclassification.
6. **Config key names:** spec names differ from repo names throughout (§3).
   Confirm adopting the spec names with aliases/migration.
7. **Genre candidate clamp value 12:** repo has both
   `canonical_genres_total: 12` and a `selection_pool: 6`; confirm which is the
   spec's `canonical_candidates_max`.
8. **Age cohort minimum:** both are 100 today (`minimum_tracks` vs
   `minimum_cohort_tracks`); confirm rename only.
9. **`rating_source` migration:** the spec's `USER_MANUAL_OVERRIDE` requires
   explicit provenance; repo already does this. Confirm no data backfill marks
   legacy rows as manual.

---

## 8c. Phase 2 status (implemented)

- `services/popularity/rating_v2/evidence.py`: LB reliability classes, catalogue
  shrinkage (`reliability_k`), catalogue-only-5★ minimum, single identity
  confidence, timing windows, campaign strength, single classes, weighted
  rating confidence, rating-mode selection, V2→V2 hysteresis, deep-cut
  displacement.
- Engine: LB reliability annotated per row; measured percentile drives the
  0.90/0.60 thresholds while the shrunk percentile is persisted; catalogue-only
  5★ requires the configured minimum; single identity/campaign/timing/class
  computed; rating mode and confidence persisted; identity columns
  (`canonical_song_id`, `recording_id`, `version_class`, `core_album_id`,
  `is_core_track`) populated; 5★ candidate flags and upper-tier ranks; deep-cut
  displacement; V2→V2 hysteresis before the version cap.
- Service: all new diagnostics are written by `persist_v2_diagnostics`
  (`rating_mode`, LB sample, shrunk percentile, album status, candidate/rank/
  exception, collision, confidence, hashes, cohorts, single dimensions,
  identity).
- Tests: `tests/test_phase2_evidence_and_policy.py`,
  `tests/test_phase2_diagnostics_persist.py`.

Phase 2 not yet covered (deferred/limitations):
- The detector still emits legacy `single_confidence`; identity/campaign
  confidence and timing are derived from it (unknown timing preserves the
  legacy class). Wiring the detector to emit two raw dimensions is next.
- Discogs video evidence scoring is not yet integrated.
- The rating-confidence gate is computed and persisted but not yet enforcing
  the delta/auto-apply policy.
- V1/V2 comparison export and the machine-readable invariant report await
  Phase 5.
- Canonical catalogue dedupe across albums (greatest-hits/remaster copies) is
  still album-scoped.

## 8d. Phase 2B status (implemented)

- Single detector evidence wired end to end:
  `services/enrichment/single_evidence.py` scores MB exact Single RG (+0.50),
  same recording MBID (+0.15), same canonical song (+0.08), Discogs exact
  (+0.20), Discogs video exact title (+0.08) / official (+0.12) / fuzzy
  (+0.04 at similarity >= 0.92). Video cannot establish a single alone.
- `detect_single_for_track` accepts `album_release_date`, computes timing,
  campaign/identity confidence, class and match type, and persists the six new
  columns via `update_track_single_status(extra=...)`; `track_stage` passes the
  album release date.
- Rating-confidence apply gate enforced in `run_rating_v2` (apply only):
  delta <= 1 needs >= 0.60; delta >= 2 needs >= 0.80 AND a material evidence
  change; otherwise the previous rating is preserved with a review reason.
- Canonical catalogue dedupe: VA and compilation albums no longer add catalogue
  observations; compilation-only songs can still be ranked against the artist
  population without adding to it.
- 5★ size ceilings formalised and tested: 1-2 (1/1), 3-5 (1/2), 6-8 (2/3),
  9+ (3/4).
- `test_locked_five_star_not_revoked` classified obsolete V1 and skipped with
  a pointer to the V2 cap/slot suites.

## 8e. Phase 3 status (implemented)

- `services/enrichment/genre_pipeline.py`: one documented entry point with the
  exact SPEC stage order, deterministic candidate key, family-ambiguity check
  (GENRE_AMBIGUOUS), input hash and diagnostic envelope. `_aggregate_genres_v2`
  now calls it.
- Provider policy: MB/LB/Wikidata/Discogs/AudioDB evidence; Navidrome 0.
  Last.fm is excluded from `GENRE_EVIDENCE_SOURCES` (effective weight zero);
  its default weight is kept non-zero only for legacy synthetic tests.
- Soundtrack/Comedy remain vocabulary markers (never core slots); Film Score
  and Comedy Rock remain genres.
- Limits preserved: canonical clamp 12, scored pool 6, core 3.
- Raw values are not clamped before classification; the clamp applies to the
  canonical candidate set.
- Genre diagnostics/hash persisted via migration 048.
- Frozen fixtures for the eight named cases; invariant tests added.

Phase 3 limitations: Spotify is not collected (weight defined only); file writes
are not yet blocked on GENRE_AMBIGUOUS (pipeline returns `blocked=True`).

## 8f. Phase 3B status (implemented)

- Last.fm default genre weight is literal 0.00; legacy synthetic selection
  tests inject a test-only 0.70 weight explicitly.
- Genre diagnostics (`genre_input_hash`, `genre_diagnostics`,
  `genre_pipeline_version`) are written atomically with the final genres by:
  album tag sync (scan finalise), the VA per-track writer, and genre resync.
- Invariant test proves >12 raw values are classified (a specific genre after
  position 12 survives).
- Pipeline evidence is order-insensitive: provider keys and value lists are
  sorted before scoring, and the hash sorts values; a permutation test proves
  identical candidates, final genres, markers and hash.
- Hybrid rescue persists `STRONG_SINGLE_GROUP` / `MULTI_GROUP`; direct
  track/album evidence is required, single-group rescue requires the child to
  match the strongest parent, artist-only evidence cannot rescue.
- Spotify remains inactive: its values are skipped in collection and excluded
  from the input hash/source groups until a collector exists.
- Candidate diagnostics expose pre-clamp rank, post-clamp rank, scored-pool
  rank, selected position, parent support, hybrid rescue route, family-guard
  outcome and rejection reason.

Phase 3B limitation: diagnostics are written on the three main generated-genre
commit paths; the manual genre edit path intentionally records `user_manual`
provenance and is not reclassified as generated output.

## 8i. Phase 5 status (migration and production validation tooling)

- `migrations/versions/049_phase5_rollback.py` adds:
  - `rating_migration_runs`
  - `rating_migration_snapshots` (per-track stars, provenance, genres,
    playlists, file-tag values; unique run+track).
- `services/popularity/rating_v2/phase5_validation.py`:
  - `create_snapshot`: refuses to overwrite a run; captures rollback state.
  - `rollback`: restores stars, provenance, genres and clears `previous_stars`.
  - `classify_provenance` / `migrate_provenance`: explicit user provenance is
    preserved; legacy/ambiguous ratings become `LEGACY_POPULARR_V1`; never
    creates `USER_MANUAL_OVERRIDE`.
  - `export_dry_run`: one CSV row per track with identity, current, V2,
    population, single, LB and quality columns; no writes.
  - `rating_distribution`, `validate_album_caps`, `validate_singles`,
    `validate_generated_playlists`, `validate_genre_provenance`.
- `scripts/phase5_validation.py` CLI: `snapshot`, `dry-run`,
  `migrate-provenance`, `rollback`, `report`.

Validation run status:
- Tooling and rollback drill are covered by `tests/test_phase5_validation.py`
  (8 passing).
- A real production-library execution could not be performed in this
  environment: the PostgreSQL driver is installed, but no PostgreSQL server is
  listening on the configured localhost:5432, so no artifacts were produced.
  Run the CLI in the deployment environment before tuning anything.

Phase 5 review additions:
- Rollback now restores/synchronises all cutover surfaces: DB stars, file rating
  tags, DB genres, file genre tags, Navidrome ratings, generated playlists and the
  reverse `playlists_included_in` index. Snapshot stores actual file rating/genre
  values when readable.
- `report` now includes playlist invariants: below-4★, duplicate canonical,
  artist-cap, core-genre marker leakage and lower-star-selected while an eligible
  higher star exists.
- `POPULARITY_REPORT_COLUMN_SOURCES` now maps every CSV column to its SQL
  expression and authoritative source. `genres` is `tracks.genres` — the FINAL
  generated output, qualified by `genre_source`; it is not a provider/file tag.
- Navidrome rating application is bounded-parallel; the serial per-track loop
  multiplied HTTP timeouts into hour-long applies.
- Genre/playlist resync preview suppresses all create/remove counts when the
  server playlist listing is empty/unavailable, so a listing timeout cannot
  present 16 existing playlists as NEW.
- Genre provenance: `validate_genre_provenance` now reports counts by
  `genre_source` AND `genre_pipeline_version`; resync skips only `user_manual`,
  so `original_file` legacy values are regenerable. Added
  `reclassify_inferred_manual_genres` for user_manual rows with no recorded
  `manual_genres`.
- No-evidence genre rows are canonicalised (aliases, max 3 core, markers kept)
  and stamped `genre_status=NEEDS_EVIDENCE` instead of retaining a >3-core
  blend. Migration 051 adds `genre_status`; provenance report adds
  unchanged-reason counts MATCHES / NO_ALLOWED_EVIDENCE / USER_MANUAL.
- Dry-run export now carries current genres and a backfilled
  `current_rating_source` (LEGACY_POPULARR_V1/POPULARR_V2) for rows with no
  stored provenance. `backfill_rating_provenance()` performs the real DB
  backfill before apply.
- Single timing uses only a matched single-source date (Discogs/MB metadata),
  cached per canonical track for the run. No album-track date fallback;
  unavailable date stays UNKNOWN.
- Year-only single evidence is compared at year precision and persisted as
  `single_date_precision=YEAR` (migration 054): same/prior year -> ALBUM_CYCLE
  with lower campaign confidence, +1 -> POST_ALBUM, +2 or more -> RETROSPECTIVE.
  Precision is exported in the dry-run CSV.
- Album caps include preserved/legacy core rows; excess 5★ is capped and the
  4★ budget is `cap - kept_five`, with exception accounting on kept rows only.
- Album core dedupes by canonical_song_id, not title alone.
- Playlist index replace collapses duplicate track IDs (the reported 70 cases);
  marker leakage is checked only for genre-filtered playlists, not decades.
- Raw genre pool clamp: the `by='order'` path is deleted. An oversized unscored
  pool is ranked by SPECIFICITY (word count) then lexically; evidence scores
  still win when present. Clamp logging is deduped per dropped-set at DEBUG.
  `tests/test_no_raw_genre_clamp.py` fails if an order clamp reappears.
- `scripts/repair_stale_genre_blends.py` re-derives pre-968c10d1 >12-genre
  blends from the track's own evidence via `run_genre_pipeline` (dry-run by
  default, `--apply` to write).
- SCAN CONFIG banner now prints the Rating V2 config (curve, album caps, live
  cap/penalty, apply workers/batch) alongside the single-detection block.
- Album save adds `disk_status` (COMPLETE / BACKGROUND_QUEUED /
  CONTINUES_IN_BACKGROUND) so a backgrounded-or-abandoned save no longer reads
  as an unexplained contradiction.
- Star Ratings page rewritten around Rating V2:
  - One rating path on the page: Preview V2 / Apply V2 / Phase 5 Dry Run /
    Download CSV. The V1 "Star Rating Resync" card, its Preview/Apply buttons
    and its three switches were removed from the page and the schema;
    `resync_star_ratings` still forwards to `run_rating_v2` because
    `rating_v2.enabled` is a forced no-op, so the V1 body is unreachable.
  - V1-only settings moved into a collapsed, read-only "Legacy V1 (not used by
    Rating V2)" panel: confidence boundaries, Log-MAD audit, interlude filter,
    era 5★ caps. Each says in the panel what reads it.
  - Single-source confidence DROPDOWNS replaced by numeric V2 weights
    (`rating_v2.single_evidence`, MB 0.50 / recording 0.15 / canonical 0.08 /
    Discogs 0.20 / video exact 0.08, official 0.12, fuzzy 0.04). Last.fm is not
    offered.
  - Upper-tier bands gained the 1–1 and 2–2 bands and a per-band 5★/exception
    editor (`upper_tier_limits.band_5star`, e.g.
    `9-12:normal=3,peak=4,exceptions=1`). The global Single Exceptions field now
    only describes the 21+ album.
  - `age_normalisation.windows_days` and `essential.sort` are `csv` kind, so they
    render and parse as comma-separated; validation rejects a list literal or an
    empty entry.
  - "Clear stale catalogue lock" is hidden unless the API reports a dead holder
    (`stale_pid`/`stale_job`) and asks for confirmation.
  - The interlude LB outlier filter is ListenBrainz-only: the track's LB count
    against the album's LB median. The LF/LB-ratio signature still works for
    existing callers.
  - Section order: engine/actions → popularity input → age → star thresholds →
    album caps → single evidence → versions/live → short tracks → compilations →
    single-artist compilations → Various Artists → Essential → Apply (collapsed)
    → Legacy V1 (collapsed).

- Test-suite cleanup (stale tests + real bugs they hid):
  - **Real bugs found and fixed while triaging:**
    - Genre cover regeneration compared only the playlist id, so a CHANGED
      prompt never regenerated. It now compares the prompt digest too.
    - A genuinely seasonal album could be emptied of its MUSICAL genres: a
      provider that only said "Christmas" counted as the second voice that lets
      the corroboration gate drop the single-source "Rock". Holiday-only
      providers no longer count as a musical voice.
    - `helpers/secret_key._derived_fallback` called `os.uname()`, which does not
      exist on Windows — it now goes through a portable `_hostname()`.
    - `downloads.quality.allowed_formats` defaulted to flac/mp3/m4a while its
      own docstring and test say flac+mp3; the code was aligned to the doc.
  - **Stale tests rewritten to the current contract** (schema-rendered controls
    instead of hand-written ids; display-case genre output; external-only artist
    fallback; cached misses; V2 single class; Navidrome is not genre evidence;
    playlist-order default `stars_v2`; `would_change` preview count; test
    doubles for `_qualifying_tracks`, `_resolve_max_per_artist`, the Navidrome
    fake response's `content`/`text`, and the FLAC fake's `tags`).
  - Result: the full suite goes from **355 failures at HEAD to 287, with zero
    new failures** and 68 fixed. The remaining failures are outside this work
    and are dominated by environmental issues (no Postgres/SQLite fixtures, no
    network, Windows path assumptions).

- Genre / playlist config review (no threshold changes):
  - **P0-1** Navidrome and Last.fm source weights are a forced invariant: the
    engine sets both to 0.0 AFTER merging config, so a saved `source_weights`
    block cannot re-enable them. The page shows them read-only at 0.00 and the
    save omits them.
  - **P0-2** The resync preview headline reads `would_change` (all rows the
    rewrite would touch) instead of `changed` (the auto-applied subset), so the
    header and the table agree; `held_back` is shown alongside.
  - **P0-3** A proposed core spanning 3+ distinct families is `auto_reject`
    (`multi_family_blend`). The reported Acoustic -> Black Metal + Chiptune +
    Conscious Hip-Hop blend passed because "Acoustic" is a marker, so the
    before-family was empty and the change guard never fired.
  - **P1-4** Legacy Source Weights and Genre Synonyms moved into a collapsed
    Legacy panel.
  - **P1-5** Maximum Genres help text says default 3 (was 4).
  - **P1-6** Track Ordering gains `stars_v2` (stars, then V2 adjusted score) as
    the default; `final_score` is the retired V1 mode, kept only for configs that
    name it.
  - **P1-7** Parent rollups honour a config-driven exclusion map; Punk no longer
    collects Post-Punk, Hardcore Punk or Ska (leaf playlists unchanged).
  - **P1-8** Hit Singles and Hidden Gems use the V2 single class
    (`single_confidence_class`), falling back to the legacy `is_single` flag only
    for rows the V2 apply has not reached.
  - **P1-9** Great Covers help text is 4★–5★.
  - The 2nd/3rd-slot relative-floor rejection is exported with its own reason
    code (`BELOW_RELATIVE_FLOOR`) and the leader/slot it lost to; the 0.45 floor
    itself is unchanged.

- Genre resync review fixes:
  - `preview_genres(with_evidence_audit=True)` returns one row per track with the
    provider evidence the pipeline READ, every classified candidate with its
    score/specificity/sources and its rejection reason, plus the stored value
    and pipeline hash — so "was the subgenre never stored, or dropped by
    aggregation?" is answerable from production data.
  - Artist fallback is built ONLY from external artist-level providers. The
    local `tracks.genres` branch was removed: it re-fed Popularr's own output
    (and VA blends) back in, which is why `from_local=True` pairs appeared
    across unrelated artists.
  - Artist fallback values go through the same vocabulary classifier as track
    evidence, so moods/geography/audience/source artefacts (Atmospheric,
    Australian, female vocalists, 5+ Wochen, Eurovision, video games) cannot
    occupy a slot. Capped at 2 (artist-only fills at most one).
  - The fallback cache stores EMPTY results too, so one artist resolves once per
    run and the same input always gives the same answer.
  - `resync_genres` refuses to start while PostgreSQL is recovering (waits 60s,
    then returns `aborted` with a clear message) so a degraded run cannot
    produce unusable index/preview results.
- slskd login health: `connection_status` requires both connected AND logged in
  (legacy "Connected" accepted; explicit isLoggedIn=false wins).
- Search ownership survives restarts via `slskd_owned_searches` (migration 052).
- Search query construction keeps contractions ("Don't"/"Can't"), strips feat.
  credits and edition brackets on the first attempt.
- Search execution is bounded to 2 concurrent searches with a 5s minimum gap.
- Unowned terminal searches older than the orphan age are deleted in the first
  sweep; a regression covers all four logged Completed-flag variants.
- Stale reconciliation queue added (`stale_track_reconciliation`, migration 053);
  protected unconfirmed-local-edit rows become REVIEW_REQUIRED and are
  idempotently tracked instead of recurring forever.
- Zero-result health pause is persisted as a visible search warning and shown on
  the dashboard without claiming a service outage.
- CATALOGUE_MUTATION_LOCK now writes holder metadata (pid/job/held-since),
  clears stale dead-process metadata, uses a bounded wait, and exposes
  `/api/catalogue/lock/status`. Phase 5 dry run labels itself PARTIAL when the
  lock was held.
- Navidrome rating delivery moved to a resumable `rating_push_queue`
  (migration 050). DB stars commit first; push is a separate queue with
  per-track retry/backoff (ReadTimeout/database locked) and a bounded drain
  (default 4 workers, configurable `rating_v2.apply.navidrome_workers`).
- `CATALOGUE_MUTATION_LOCK` added as one re-entrant process + file lock used by
  Navidrome import, Rating V2 apply, genre apply, album file-tag sync,
  destructive cleanup and playlist publishing.
- Navidrome import: successful-import watermark now advances an independent
  wall-clock `last_import_watermark_at` used for delta queries, so a server
  scan that never advances cannot replay the same delta window. Progress now
  carries explicit RUNNING / PARTIAL_FAILURE / CANCELLED / COMPLETED / FAILED
  job states.
- slskd search sweep: terminal flag parsing covers all `Completed, *` states.
  Terminal searches older than `queue.search_orphan_age_seconds` (default 1h)
  are DELETED regardless of ownership; owned terminal searches are deleted
  immediately. Non-terminal searches past the max timeout are stopped once and
  deleted on the next sweep. One summary line per sweep.
- Search queue: zero-result streak default raised to 10 and now opens a separate
  automatic-search health pause without claiming a service outage. Per-track
  backoff defaults are 5m / 15m / 1h / 6h / 24h.
- Config now has a "Run Phase 5 Dry Run" action. It runs read-only in the
  background, writes CSV/JSON artifacts, and the Dashboard shows a completed
  report card with download links.

Remaining import work (not yet implemented):
- per-field metadata authority for release-year conflicts
- fully persisting/naming processed/failed/skipped artist lists

- `genre-dry-run` CLI command exports the genre preview without writes.
- `migrate-provenance` refuses to run without `--confirm-write`; the first
  production pass is limited to snapshot, dry-run, report and genre dry-run.
- `scripts/phase5_audit_comparison.py` builds read-only audits from a comparison
  CSV: HIGH-below-4, large deltas, album caps, compilation fallbacks,
  small-catalogue 5★ and machine-readable invariants. Missing comparison fields
  are reported as NOT_EVALUABLE, never as passing.
- Full dry-run export now adds first-observation, identity-correction,
  single-upgrade, collision, canonical-match, fallback, cap-exception and
  deep-cut fields.

Comparison audit results (`rating-v2-comparison (2).csv`, 67,085 tracks):
- LIVE calculated 5★: 0.
- HIGH singles below 4★: 390 (236 upper-tier, 96 compilation fallback,
  55 deep-cut, 2 collision, 1 hysteresis).
- |delta| >= 2: 185 (116 promotions, 69 demotions); 0★→active: 55.
- Small-catalogue 5★: 228 total, 6 non-VA/non-preserved (album-standout or
  high-single route; no catalogue-only route).
- LEGACY_FROZEN_MIGRATED: 21,850. These remain provenance-labelled; the
  comparison cannot separate full V2 recalculation from preservation.
- Rashomon: 10 tracks, 3×5★ + 3×4★; exception consumption is NOT_EXPORTED.
- MEDIUM/5★ `BASE_5`: 3 rows, all hysteresis-retained legacy rows.
- Artifacts generated under the session scratchpad `phase5-audit/`:
  high-singles-below-4.csv, large-delta-audit.csv, album-cap-audit.csv,
  single-audit.csv, small-catalogue-5star.csv, medium-base5.csv,
  rashomon-audit.csv, canonical-duplicates.json,
  core-album-violations.json, suppressed-subgenre-retention.json,
  playlist-shadow-audit.json, invariant-report.json, phase5_report.json.
- Production non-destructive commands remain blocked: no PostgreSQL server is
  available in this environment, so snapshot/full dry-run/full report/genre
  dry-run/playlist shadow audit cannot be executed here. DB-only invariants are
  marked NOT_EVALUABLE or BLOCKED, never passed.
- No apply was performed.

## 8h. Phase 4B status (publish, verify, reverse membership, diagnostics)

- `services/playlists/playlist_publish_service.py` is the single publish
  readback/compare layer:
  - `build_input_hash` threads the deterministic playlist input hash through
    `_sync_playlist_to_navidrome` for every generated builder.
  - `verify_membership` compares requested vs ACTUAL stored IDs and classifies
    SUCCESS / PARTIAL / FAILED with missing, unexpected, unresolved and counts.
  - `read_stored_membership` reads ordered IDs back from Navidrome.
  - `resolve_replacement_ids` performs one bounded identity lookup (path first,
    then exact artist+title) for stale/re-encoded IDs; the caller republishes
    once and re-verifies.
  - `record_verified_membership` rebuilds reverse membership in
    `playlists`/`playlist_entries` from STORED IDs only; FAILED retains the last
    verified state.
  - `build_diagnostics` emits the full SPEC §16 counter/timestamp payload.
- `_sync_playlist_to_navidrome` verifies after every publish and also on a
  cached/unchanged push (server drift is still detected), then records verified
  reverse membership.
- `sync_playlist_by_name` now reports `stored_song_ids` on the unchanged path.
- All seven known failures were resolved:
  - six essential-membership tests: production `db_session` is now an
    indirection over `db.engine.db_session`, so the tests exercise the real read
    path (TEST_PATCH_TARGET_BROKEN fixed at the seam).
  - covers reconciliation ordering: intentional weekly rotation owns final
    order inside a popularity band; the test now asserts verified membership
    (OBSOLETE_TEST_EXPECTATION).

Phase 4B limitations:
- Per-playlist diagnostics are available from `build_diagnostics` but not yet
  persisted to a dedicated table by every builder.
- ID reconciliation is bounded to one lookup + one republish.

Failure classification (Phase 4B):
- TEST_PATCH_TARGET_BROKEN: six `test_essential_track_artist_membership`
  failures — production now calls `db.engine.db_session` through a patchable
  indirection, so the tests exercise the real read path.
- TEST_PATCH_TARGET_BROKEN: `test_playlist_dropped_ids_name_the_tracks` fakes
  accepted positional args only; they now accept `**kwargs`.
- OBSOLETE_TEST_EXPECTATION: cover reconciliation order — weekly rotation owns
  order within a popularity band; assertion now checks membership.
- OBSOLETE_TEST_EXPECTATION: three `test_finalise_scan_mode` source assertions
  referenced pre-refactor strings; updated to the current gates and route set.
- TEST_PATCH_TARGET_BROKEN: index prune test now declares the Navidrome import
  idle (the fail-closed gate sees no `scan_states` in the test DB).

Tests: 393 playlist/index tests passed; 359 rating/genre/playlist
cross-feature tests passed; 17 Phase 4/4B tests passed.

## 8g. Phase 4 status (implemented)

- Playlist eligibility continues to read COMMITTED DB rows only
  (`stars/star_rating >= min_stars`, final `genres`); a demoted 4★→3★ row is no
  longer eligible and a promoted 3★→4★ row becomes eligible (tests).
- Canonical dedupe now groups by `canonical_song_id` first, with
  artist+normalised-title as the transitional fallback; version preference is
  STUDIO > RADIO_EDIT > ACOUSTIC > LIVE > REMIX > DEMO, applied in both the
  Essential and genre Top Tracks dedupe.
- Higher-star-first selection is retained/enforced in the genre ranking
  (stars before reach); a pure `select_top_tracks` helper proves invariant C and
  the artist-cap behaviour (6th A never displaces an eligible B).
- `services/playlists/playlist_integration.py` adds deterministic
  `playlist_input_hash` and `membership_status` (SUCCESS/PARTIAL/FAILED with
  unresolved IDs) primitives.
- Tests: demotion/promotion eligibility, canonical grouping/version preference,
  five-star-first selection, artist caps, hash order-independence, verification
  status.

Phase 4 limitations:
- The builders already rebuild from the committed DB and targeted genre
  refreshes query the complete population for affected genres, but the new
  input hash and membership_status primitives are not yet threaded into every
  builder's Navidrome publish path; the existing sync already reports
  partial/unresolved IDs.
- `playlists_included_in` continues to be rebuilt by `refresh_playlist_index`
  from the playlist index; wiring it explicitly to verified stored membership is
  a follow-up.
- Empty-pool rebuilds and cover/version-specific playlists retain their existing
  version policies.

```text
Phase: 0 — Repository gap analysis
Status: Complete (plan only)

Files created: IMPLEMENTATION_PLAN.md
Files modified: none
Database migrations: none
Config keys added/changed: none

Tests added: none
Tests passed: n/a (no code changes)
Tests failed: n/a

Invariant results: not run (no code changes)

Known limitations:
- The plan maps grouped sections; every SPEC section number is covered above,
  but exact line-level mapping for each of the 45 sections will be refined in
  Phase 1 as files are touched.
- Current repo already implements most of §13–§16, §25–§31; the gaps are
  identity persistence, single confidence dimensions/timing, shrinkage,
  hysteresis, confidence gates, deep-cut displacement, input hashes,
  diagnostics, invariant report and frozen fixtures.

Spec conflicts/ambiguities: see section 8 (9 items).

Recommended next phase action: confirm the conflicts in section 8, then start
Phase 1 (schema, config aliases, identity). No production code changed yet.
```

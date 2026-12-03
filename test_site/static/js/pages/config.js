/* ==========================================================================
   static/js/pages/config.js
   Config page — config collection, save, raw YAML editor, multi-user
   management.

   Self-contained cards live in js/pages/config/*.js and load BEFORE this file:
     safe-shutdown.js, essentia.js, upcoming-sources.js, retry-scheduler.js,
     metadata-heal.js, users.js, excluded-artists.js, strip-keywords.js,
     genre-vocabulary.js, popularity-export.js, star-resync.js,
     genre-playlist-resync.js, file-preview.js, ratings-sync.js.

   Load order:
       utils/dom.js  →  utils/api.js  →  utils/poller.js
       ui/toast.js  →  ui/modal.js  →  ui/confirm.js  →  ui/button-state.js
       config.js

   ── DELIBERATELY PRESERVED VERBATIM ───────────────────────────────────────
   `buildConfigObject()` (~410 lines) is copied UNCHANGED from the original.
   It is a field-by-field transcription of the YAML schema — every
   getValue('some_id', default) maps one form input to one config key.
   There is no logic in it to improve, and a mechanical rewrite risks
   silently dropping or mistyping a key, which would wipe that setting on
   the next save. Same reasoning applies to SECTION_LABELS,
   validateNumericBounds, the file-name format preview, the user-card
   builders, and the entire upcoming-sources UI: all carried over as-is.

   What changed is everything AROUND them.

   ── WHAT WAS REMOVED ──────────────────────────────────────────────────────
     showToast     → ui/toast.js (see note below on the shim)
     escapeHtml    → utils/dom.js

   NOTE ON escapeHtml: this file's version was the CORRECT one — a regex map
   escaping & < > " ' — unlike the createTextNode+innerHTML variants that
   were found in main.js, dashboard.js, playlists_index.js and
   upcoming_releases.js, all of which left quotes unescaped. utils/dom.js
   adopted THIS implementation, so behaviour here is unchanged.

   NOTE ON showToast: config.js's version was bound to a #configToast
   element (a Bootstrap Toast) and shadowed main.js's global toast, because
   config.js loaded after main.js. It also silently no-opped when
   #configToast was absent (`if (!toastEl) return;`). ui/toast.js builds its
   own container and does not depend on any page-specific markup, so the
   #configToast element in config.html is now unused and can be deleted.
   showToast(title, message, type) below is kept as a thin shim over
   ui/toast.js so the ~40 call sites in the preserved blocks did not need to
   be individually rewritten.

   ── BUGS FIXED ────────────────────────────────────────────────────────────
   1. THE ESSENTIA DOWNLOAD POLL RETRIED FOREVER.
          .catch(() => {
            _essentiaDownloadPollTimer = setTimeout(pollEssentiaDownloadStatus, 3000);
          });
      No attempt cap, on EITHER the success path (which also rescheduled
      itself indefinitely while status was "downloading") or the error path.
      If the endpoint 404'd, or the download finished but the status route
      errored, this polled every 2–3 seconds for the life of the page. It is
      now a managed poller with a ~20-minute ceiling that also stops on
      teardown.

   2. saveConfig HELD TWO COMPETING TIMEOUTS. A 45s AbortController on the
      fetch AND a 60s `safetyReset` that force-restored the button. The
      second existed only because the promise chain could break without the
      first firing. api.postJson resolves or rejects exactly once, and
      buttonState.withBusy restores in a `finally`, so both are gone.

   3. saveRawYaml TREATED EVERY RESPONSE AS SUCCESS.
          fetch(url, {...}).then(() => { showToast('Success', ...) })
      No `response.ok` check — the .then fires on a 500 just as readily as a
      200, so a rejected YAML save reported "Configuration saved
      successfully" and closed the modal. Now checks the response.

   4. toggleSyncRatingsToAllUsers reverted its checkbox on a rejected
      response but NOT on a thrown network error — one of its two catch
      paths left the toggle showing a state that was never actually saved.
      Both paths revert now.
   ========================================================================== */

(function (global) {
  'use strict';

  const SAVE_TIMEOUT_MS = 45000;


  function esc(value) {
    return (global.escapeHtml || ((v) => String(v == null ? '' : v)))(value);
  }

  // ── Utility functions (preserved) ───────────────────────────────────────

  // ── User context ─────────────────────────────────────────────────────────

  function setActiveUserContext(userIndex) {
    localStorage.setItem('selectedNavidromeUser', userIndex);
    const notice = document.getElementById('userContextNotice');
    if (notice) {
      notice.textContent = 'User context updated for this browser.';
      notice.classList.remove('d-none');
    }
  }

  // ── Field readers ────────────────────────────────────────────────────────
  //
  // ⚠️ IIFE SCOPE ON PURPOSE — do NOT move these back inside
  // buildConfigObject().
  //
  // `collectGenreSelectionConfig()` is a SIBLING of buildConfigObject, not a
  // nested helper: it is defined further down (GENRE SELECTION ENGINE) and
  // called from *inside* buildConfigObject as
  // ``selection: collectGenreSelectionConfig()``. JavaScript resolves a free
  // variable against where the function is DEFINED, not where it is CALLED — so
  // while these lived inside buildConfigObject the collector could not see them,
  // and EVERY Config save died with
  //
  //     Could not collect config: getValue is not defined
  //
  // Declaring them once, here, makes them visible to every collector in this
  // module including buildConfigObject itself, which needs no other change.
  function getValue(id, defaultValue) {
    const el = document.getElementById(id);
    return el ? el.value : (defaultValue || '');
  }

  function getChecked(id, defaultValue) {
    const el = document.getElementById(id);
    return el ? el.checked : (defaultValue || false);
  }

  function parseNumber(id, defaultValue) {
    const el = document.getElementById(id);
    if (!el) return defaultValue;
    const v = parseFloat(el.value);
    return Number.isNaN(v) ? defaultValue : v;
  }

  // ── Build config object ─────────────────────────────────────────────────
  //
  // PRESERVED VERBATIM from the original file. See the header note: this is
  // a transcription of the YAML schema, not logic. Do not "tidy" it — a
  // dropped or renamed key silently wipes that setting on the next save.

  function collectFeatureFieldOverrides() {
    // Reads the Features & Weights card's `.feature-field` inputs (rendered
    // by config.html from config.features). Merged into the saved config so
    // a change there survives EITHER save button — before this, the main
    // Save Configuration button silently discarded feature-card edits.
    const overrides = {};
    document.querySelectorAll('.feature-field').forEach((input) => {
      const key = input.name.replace('feature_', '');
      let val = input.value;
      if (input.tagName === 'SELECT') {
        if (val === 'true' || val === 'false') val = (val === 'true');
      } else if (global.pageConfig && global.pageConfig.features && Array.isArray(global.pageConfig.features[key])) {
        val = val.split(',').map((s) => s.trim()).filter(Boolean);
      } else if (!isNaN(val) && val !== '') {
        val = Number(val);
      }
      overrides[key] = val;
    });
    return overrides;
  }

  // Features keys inherited from the old system — hidden from the UI and
  // dropped from the saved config so they stop accumulating in config.yaml.
  const LEGACY_FEATURE_KEYS = ['dry_run', 'sync', 'force', 'verbose', 'perpetual', 'batchrate', 'full_scan', 'auto_boot_navidrome_scan', 'artist'];

  function buildConfigObject() {
    // Scheduled-job settings are collected below but live under a nested
    // shape, so bind the existing section once instead of re-reading
    // global.pageConfig at every level.
    const _sched = (global.pageConfig && global.pageConfig.scheduler) || {};
    const _schedJobs = _sched.jobs || {};

    const navidrome_users = [];
    const existingUsers = (global.pageConfig && global.pageConfig.navidrome_users) || [];
    document.querySelectorAll('.user-card').forEach((card) => {
      const user = {
        user: card.querySelector('.user-nav-username').value,
        display_name: card.querySelector('.user-display-name').value,
        base_url: card.querySelector('.user-nav-url').value,
        pass: card.querySelector('.user-nav-password').value,
        lastfm_username: card.querySelector('.user-lastfm-username').value,
        listenbrainz_user_token: card.querySelector('.user-listenbrainz-token').value
      };
      const folderInput = card.querySelector('.user-nav-music-folder');
      if (folderInput) {
        user.music_folder_id = folderInput.value.trim();
      } else {
        // Cards rendered before the field existed: never drop a configured
        // library just because the form cannot show it.
        const previous = existingUsers.find(
          (item) => item.user === user.user && (item.base_url || '') === user.base_url
        );
        if (previous && previous.music_folder_id) {
          user.music_folder_id = previous.music_folder_id;
        }
      }
      if (user.user && user.base_url) {
        navidrome_users.push(user);
      }
    });

    const config = {
      navidrome_users: navidrome_users,
      matching: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.matching) || {},
        {
          fuzzy_threshold: parseFloat(getValue('matching_fuzzy_threshold', '0.80')) || 0.80,
          score_threshold: parseFloat(getValue('matching_score_threshold', '0.60')) || 0.60
        }
      ),
      // Merged over pageConfig so the scan-logging sub-blocks
      // (logging.progress/results/playlists/diagnostics) that this page does not
      // render survive a save. A bare literal deleted them on every save.
      logging: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.logging) || {},
        {
          level: getValue('log_level', 'info').toLowerCase(),
          progress: Object.assign(
            {},
            ((global.pageConfig && global.pageConfig.logging
              && global.pageConfig.logging.progress) || {}),
            {
              show_track_starts: getChecked('log_show_track_starts', false),
              show_track_completions: getChecked('log_show_track_completions', false),
              heartbeat_seconds: (() => {
                const raw = parseInt(getValue('log_heartbeat_seconds', '15'), 10);
                return Number.isFinite(raw) ? Math.max(1, Math.min(3600, raw)) : 15;
              })()
            }
          ),
          results: Object.assign(
            {},
            ((global.pageConfig && global.pageConfig.logging
              && global.pageConfig.logging.results) || {}),
            {
              show_final_ratings: getChecked('log_show_final_ratings', true),
              show_final_genres: getChecked('log_show_final_genres', true),
              show_provisional_scores: getChecked('log_show_provisional_scores', false),
              genre_display: getValue('log_genre_display', 'defaults_with_exceptions') || 'defaults_with_exceptions'
            }
          ),
          playlists: Object.assign(
            {},
            ((global.pageConfig && global.pageConfig.logging
              && global.pageConfig.logging.playlists) || {}),
            {
              show_created: getChecked('log_show_created', true),
              show_updated: getChecked('log_show_updated', true),
              show_failed: getChecked('log_show_failed', true),
              show_unchanged_individually: getChecked('log_show_unchanged', false)
            }
          ),
          diagnostics: Object.assign(
            {},
            ((global.pageConfig && global.pageConfig.logging
              && global.pageConfig.logging.diagnostics) || {}),
            {
              provider_payloads: getChecked('log_provider_payloads', false)
            }
          )
        }
      ),
      slskd: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.slskd) || {},
        {
          enabled: getChecked('slskd_enabled'),
          web_url: getValue('slskd_web_url'),
          api_key: getValue('slskd_api_key'),
          // Stale-search cleanup cadence: run it once every N searches rather
          // than before every one.  0 DISABLES it ("never"), which is why this
          // is NOT guarded with `|| 10` — that would turn 0 back into 10.
          search_cleanup_interval: (() => {
            const raw = parseInt(getValue('slskd_search_cleanup_interval', '10'), 10);
            return Number.isFinite(raw) ? Math.max(0, raw) : 10;
          })(),
          timeouts: Object.assign(
            {},
            ((global.pageConfig && global.pageConfig.slskd && global.pageConfig.slskd.timeouts) || {}),
            {
              min_retry_delay_minutes: parseInt(getValue('slskd_min_retry_delay', '60')) || 60,
              long_retry_delay_minutes: parseInt(getValue('slskd_long_retry_delay', '1440')) || 1440,
              remotely_queued_timeout_minutes: parseInt(getValue('slskd_remotely_queued_timeout', '60')) || 60,
              active_state_timeout_minutes: parseInt(getValue('slskd_active_timeout', '240')) || 240,
              inter_item_delay_seconds: parseInt(getValue('slskd_inter_item_delay', '5')) || 5
            }
          )
        }
      ),
      wikidata: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.wikidata) || {},
        {
          musician_terms: getValue('wikidata_musician_terms', '')
            .split(',')
            .map((term) => term.trim())
            .filter(Boolean)
        }
      ),
      queue: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.queue) || {},
        {
          matching: Object.assign(
            {},
            ((global.pageConfig && global.pageConfig.queue && global.pageConfig.queue.matching) || {}),
            {
              threshold: parseFloat(getValue('queue_match_threshold', '0.65')) || 0.65,
              partial_match: parseFloat(getValue('queue_match_partial', '0.7')) || 0.7,
              strict_duration_sec: parseInt(getValue('queue_strict_duration', '2')) || 2,
              tolerance_duration_sec: parseInt(getValue('queue_tolerance_duration', '5')) || 5,
              detect_live_tracks: getChecked('queue_detect_live', true),
              detect_remix_tracks: getChecked('queue_detect_remix', true),
              detect_compilations: getChecked('queue_detect_compilations', true)
            }
          ),
          search_backoff_hours: getValue('queue_search_backoff_hours', '4, 12, 24')
            .split(',').map((s) => parseInt(s.trim(), 10))
            .filter((n) => !isNaN(n) && n > 0),
          failure_retry_delay_minutes: parseInt(getValue('queue_failure_retry_delay_minutes', '30')) || 30,
          pre_release_retry_weekday: parseInt(getValue('queue_pre_release_retry_weekday', '4')) || 4,
          miss_retry_weekday: parseInt(getValue('queue_miss_retry_weekday', '3')) || 3,
          miss_retry_time: getValue('queue_miss_retry_time', '18:00'),
          search_max_wait_seconds: parseNumber('queue_search_max_wait_seconds', 150),
          fallback_search_max_wait_seconds: parseNumber('queue_fallback_search_max_wait_seconds', 20),
          search_empty_abort_seconds: parseNumber('queue_search_empty_abort_seconds', 90),
          search_empty_shrink_after: parseNumber('queue_search_empty_shrink_after', 4),
          search_shrunken_wait_seconds: parseNumber('queue_search_shrunken_wait_seconds', 8),
          // Auto-restart of a STOPPED queue processor. Cooldown is floored here
          // as well as server-side, so a typed 0 cannot be saved as "restart in
          // a tight loop" and then be silently clamped on load.
          auto_restart: Object.assign(
            {},
            ((global.pageConfig && global.pageConfig.queue && global.pageConfig.queue.auto_restart) || {}),
            {
              enabled: getChecked('queue_auto_restart_enabled', true),
              cooldown_seconds: Math.max(30, parseInt(getValue('queue_auto_restart_cooldown_seconds', '300'), 10) || 300)
            }
          )
        }
      ),
      lastfm: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.lastfm) || {},
        {
          min_artist_plays: parseInt(getValue('lastfm_min_artist_plays', '20')) || 20,
          min_similarity_score: parseFloat(getValue('lastfm_min_similarity', '0.46')) || 0.46,
          max_similar_per_artist: parseInt(getValue('lastfm_max_similar', '5')) || 5,
          max_albums_per_artist: parseInt(getValue('lastfm_max_albums', '5')) || 5,
          recent_months: parseInt(getValue('lastfm_recent_months', '3')) || 3,
          cache_ttl_hours: parseInt(getValue('lastfm_cache_ttl', '24')) || 24,
          max_retries: parseInt(getValue('lastfm_max_retries', '3')) || 3,
          retry_backoff: parseFloat(getValue('lastfm_retry_backoff', '1.5')) || 1.5,
          rate_limit_delay: parseFloat(getValue('lastfm_rate_limit', '0.5')) || 0.5,
          // ⚠️ 0 is a MEANINGFUL value here ("unlimited"), so it must survive
          // the `|| fallback` idiom every other field above uses.
          daily_call_limit: (() => {
            const raw = getValue('lastfm_daily_call_limit', '50000');
            const parsed = parseInt(raw, 10);
            return Number.isFinite(parsed) && parsed >= 0 ? parsed : 50000;
          })()
        }
      ),
      filesystem: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.filesystem) || {},
        {
          audio_formats: getValue('filesystem_audio_formats', '.mp3, .flac, .m4a, .ogg, .wav, .aac, .wma')
            .split(',')
            .map((ext) => ext.trim())
            .filter(Boolean)
        }
      ),
      playlists: {
        essential_playlists_enabled: getChecked('playlists_essential_enabled', true),
        essential_include_featured: getChecked('playlists_essential_include_featured', true),
        essential_name_template: getValue('playlists_essential_name_template', '{artist} - Essential Collection'),
        genre_playlists_enabled: getChecked('playlists_genre_playlists_enabled', true),
        new_music_playlist_enabled: getChecked('playlists_new_music_enabled', true),
        genre_playlists_delete_enabled: getChecked('playlists_genre_delete_enabled', true),
        genre_playlists_create_threshold: parseInt(getValue('playlists_genre_create_threshold', '100'), 10) || 100,
        genre_playlists_delete_threshold: parseInt(getValue('playlists_genre_delete_threshold', '80'), 10) || 80,
        genre_playlists_min_stars: parseInt(getValue('playlists_genre_min_stars', '4'), 10) || 4,
        // ⭐ Also pool each track into its BASE genre (Metalcore -> Metal). Leaf
        // playlists are kept. Default ON, matching the backend getter.
        genre_playlists_parent_rollups: getChecked('playlists_genre_parent_rollups', true),
        genre_playlists_max_genres: parseInt(getValue('playlists_genre_max_genres', '3'), 10) || 3,
      // ⚠️ 0 means "no cap", so a `|| 300` guard would make it impossible to
      // express — mirror the max_per_artist collector below.
      genre_playlists_max_tracks: (() => {
        const raw = parseInt(getValue('playlists_genre_max_tracks', '300'), 10);
        return Number.isFinite(raw) && raw >= 0 ? raw : 300;
      })(),
      //: Cap on one artist's Essential Collection.
      essential_max_tracks: (() => {
        const raw = parseInt(getValue('playlists_essential_max_tracks', '50'), 10);
        return Number.isFinite(raw) && raw > 0 ? raw : 50;
      })(),
      // ── Essential VOCALIST collections (cross-project) ────────────────
      essential_vocalists_enabled: getChecked('playlists_essential_vocalists_enabled', true),
      essential_vocalists_include_featured: getChecked('playlists_essential_vocalists_include_featured', true),
      essential_vocalists_name_template: getValue('playlists_essential_vocalists_name_template', '{artist} - Essential Vocalist Collection') || '{artist} - Essential Vocalist Collection',
      essential_vocalists_min_tracks: parseInt(getValue('playlists_essential_vocalists_min_tracks', '15'), 10) || 15,
      essential_vocalists_min_release_groups: parseInt(getValue('playlists_essential_vocalists_min_release_groups', '4'), 10) || 4,
      essential_vocalists_min_projects_with_five: parseInt(getValue('playlists_essential_vocalists_min_projects_with_five', '2'), 10) || 2,
      essential_vocalists_min_project_tracks: parseInt(getValue('playlists_essential_vocalists_min_project_tracks', '5'), 10) || 5,
      essential_vocalists_min_projects: parseInt(getValue('playlists_essential_vocalists_min_projects', '3'), 10) || 3,
      essential_vocalists_min_outside_dominant: parseInt(getValue('playlists_essential_vocalists_min_outside_dominant', '5'), 10) || 5,
      essential_vocalists_min_outside_ratio: (() => {
        const raw = parseFloat(getValue('playlists_essential_vocalists_min_outside_ratio', '0.25'));
        return Number.isFinite(raw) ? Math.max(0, Math.min(1, raw)) : 0.25;
      })(),
      essential_vocalists_max_tracks: parseInt(getValue('playlists_essential_vocalists_max_tracks', '50'), 10) || 50,
      // ⚠️ THE EIGHT OPTIONAL PLAYLIST FAMILIES.
      //
      // These were absent from this collector while the BACKEND read every one
      // of them, and ``save_config`` replaces the whole ``playlists`` section
      // (only top-level sections are carried forward). So any save from this
      // page DELETED all of these keys, resetting every family to its code
      // default — the toggles appeared to do nothing because the value was
      // never written. Every id below must exist in
      // ``test_site/templates/Pages/config.html``; a collector with no input
      // reads its default and force-writes that instead.
      decade_playlists_enabled: getChecked('playlists_decade_enabled', false),
      decade_playlists_name_template: getValue('playlists_decade_name_template', '{decade}s - Top Tracks') || '{decade}s - Top Tracks',
      decade_playlists_min_tracks: parseInt(getValue('playlists_decade_min_tracks', '50'), 10) || 50,
      decade_playlists_max_tracks: parseInt(getValue('playlists_decade_max_tracks', '200'), 10) || 200,
      hit_singles_playlist_enabled: getChecked('playlists_hit_singles_enabled', false),
      hit_singles_playlist_name: getValue('playlists_hit_singles_name', 'Hit Singles') || 'Hit Singles',
      hit_singles_max_tracks: parseInt(getValue('playlists_hit_singles_max_tracks', '250'), 10) || 250,
      hidden_gems_playlist_enabled: getChecked('playlists_hidden_gems_enabled', false),
      hidden_gems_playlist_name: getValue('playlists_hidden_gems_name', 'Hidden Gems') || 'Hidden Gems',
      hidden_gems_max_tracks: parseInt(getValue('playlists_hidden_gems_max_tracks', '200'), 10) || 200,
      new_releases_playlist_enabled: getChecked('playlists_new_releases_enabled', false),
      new_releases_playlist_name: getValue('playlists_new_releases_name', 'New Releases') || 'New Releases',
      new_releases_max_tracks: parseInt(getValue('playlists_new_releases_max_tracks', '100'), 10) || 100,
      covers_playlist_enabled: getChecked('playlists_covers_enabled', false),
      covers_playlist_name: getValue('playlists_covers_name', 'Great Covers') || 'Great Covers',
      covers_max_tracks: parseInt(getValue('playlists_covers_max_tracks', '150'), 10) || 150,
      // The star floor a cover must reach to be considered at all. 0 disables it.
      covers_min_stars: parseInt(getValue('playlists_covers_min_stars', '4'), 10),
      // Per-genre Great Covers. Off leaves the single library-wide playlist
      // above as the only one; on adds one playlist per selected main genre.
      covers_genre_playlists_enabled: getChecked('playlists_covers_genre_enabled', false),
      covers_genre_playlists_name_template: getValue('playlists_covers_genre_name_template', '{genre} - Great Covers') || '{genre} - Great Covers',
      covers_genre_playlists_min_tracks: parseInt(getValue('playlists_covers_genre_min_tracks', '12'), 10) || 12,
      covers_genre_playlists_max_tracks: parseInt(getValue('playlists_covers_genre_max_tracks', '100'), 10) || 100,
      // The checkboxes are rendered from the vocabulary's ROOT genres only, so
      // this list can never carry a subgenre. An empty selection is a real
      // choice (split on, no genre playlists) and stays [].
      covers_genre_playlists_genres: Array.from(
        document.querySelectorAll('.playlist-cover-genre:checked')
      ).map((el) => el.value).filter(Boolean),
      acoustic_playlist_enabled: getChecked('playlists_acoustic_enabled', false),
      acoustic_playlist_name: getValue('playlists_acoustic_name', 'Acoustic Essentials') || 'Acoustic Essentials',
      acoustic_max_tracks: parseInt(getValue('playlists_acoustic_max_tracks', '150'), 10) || 150,
      high_energy_playlist_enabled: getChecked('playlists_high_energy_enabled', false),
      high_energy_playlist_name: getValue('playlists_high_energy_name', 'High Energy & Upbeat') || 'High Energy & Upbeat',
      high_energy_max_tracks: parseInt(getValue('playlists_high_energy_max_tracks', '200'), 10) || 200,
      mood_playlists_enabled: getChecked('playlists_mood_enabled', false),
      mood_playlists_name_template: getValue('playlists_mood_name_template', '{mood} - Mix') || '{mood} - Mix',
      mood_playlists_min_tracks: parseInt(getValue('playlists_mood_min_tracks', '40'), 10) || 40,
      mood_playlists_max_tracks: parseInt(getValue('playlists_mood_max_tracks', '150'), 10) || 150,
      // Per-user favourite playlists (Favourite Artists / Favourite Albums).
      favourite_playlists_enabled: getChecked('playlists_favourite_enabled', true),
      favourite_min_stars: parseInt(getValue('playlists_favourite_min_stars', '4'), 10) || 4,
      favourite_artists_name: getValue('playlists_favourite_artists_name', 'Favourite Artists') || 'Favourite Artists',
      favourite_albums_name: getValue('playlists_favourite_albums_name', 'Favourite Albums') || 'Favourite Albums',
      sync_favourites_from_navidrome: getChecked('playlists_favourite_sync', false),
      // AI cover art for the Top Genre playlists (Gemini). Key lives in
      // api_integrations.gemini below.
      genre_playlist_ai_cover_enabled: getChecked('playlists_genre_ai_cover_enabled', true),
      genre_playlist_ai_cover_regenerate: getChecked('playlists_genre_ai_cover_regenerate', false),
      genre_playlist_ai_cover_prompt: getValue('playlists_genre_ai_cover_prompt', ''),
      playlist_order_mode: getValue('playlists_order_mode', 'final_score') || 'final_score',
      // ⚠️ Math.max(0, raw), NOT `|| 4`: 0 means "no per-artist cap", so a
      // `|| default` guard would make that impossible to express.
      //
      // ⚠️ THE FALLBACK IS 4, NOT 25. It read '25' while the template, the
      // Python resolver and the help text all said 4. A config that predates
      // the key therefore loaded as 25 in this page and — on any save — wrote
      // 25 BACK, which is the reported "the artist cap still looks like five
      // rather than three or four": the effective cap was whatever a stale
      // value happened to be, not the documented default.
      genre_playlists_max_per_artist: (() => {
        const raw = parseInt(getValue('playlists_max_per_artist', '4'), 10);
        return Number.isFinite(raw) ? Math.max(0, raw) : 4;
      })(),
      playlist_interleave_artists: getChecked('playlists_interleave_artists', true),
      // Reorders a finished playlist once per ISO week. Applied AFTER the cap,
      // so membership never changes — only the sequence.
      weekly_shuffle_enabled: getChecked('playlists_weekly_shuffle', true),
      // Which playlist FAMILIES rotate. A top-tracks chart is a shopping list
      // and rotates; an Essential collection is a ranked best-of and does not,
      // because "track 1 is their strongest" is the only thing it says.
      weekly_shuffle_genre_top_tracks: getChecked('playlists_shuffle_genre', true),
      weekly_shuffle_new_music: getChecked('playlists_shuffle_new_music', true),
      weekly_shuffle_essential: getChecked('playlists_shuffle_essential', false),
      // genre_exclusions was REMOVED — playlists pool purely from Final
      // Genres now, which are already mutually exclusive per track.
        exclude_christmas_from_playlists: getChecked('playlists_exclude_christmas', true),
        christmas_playlist_marker: getValue('playlists_christmas_marker', 'christmas') || 'christmas',
        genre_playlists_name_template: getValue('playlists_genre_name_template', '{genre} - Top Tracks'),
        excluded_artists: window.getExcludedArtistsForSave
          ? window.getExcludedArtistsForSave()
          : (((global.pageConfig || {}).playlists || {}).excluded_artists || []),
      },
      navidrome: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.navidrome) || {},
        {
          auto_public_playlists: getChecked('api_navidrome_auto_public_playlists', false),
          playlist_cover_art: getChecked('api_navidrome_playlist_cover_art', false)
        }
      ),
      // Safe shutdown for database maintenance. The auto-resume value exists so a
      // forgotten shutdown cannot leave the app dormant forever. Merged over
      // pageConfig at BOTH levels so un-rendered sibling keys survive.
      maintenance: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.maintenance) || {},
        {
          safe_shutdown: Object.assign(
            {},
            ((global.pageConfig && global.pageConfig.maintenance
              && global.pageConfig.maintenance.safe_shutdown) || {}),
            {
              enabled: getChecked('safe_shutdown_enabled', true),
              drain_timeout_seconds: parseInt(getValue('safe_shutdown_drain_timeout', '60')) || 0,
              auto_cancel_after_minutes: parseInt(getValue('safe_shutdown_auto_cancel', '120')) || 0,
              release_connections: getChecked('safe_shutdown_release_connections', true)
            }
          )
        }
      ),
      // Large album saves: past this track count the file-tagging half runs in a
      // background service, so the response is not held past Cloudflare's 100s
      // origin timeout (the reported 524).
      album_save: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.album_save) || {},
        {
          background: Object.assign(
            {},
            ((global.pageConfig && global.pageConfig.album_save
              && global.pageConfig.album_save.background) || {}),
            {
              enabled: getChecked('album_save_background_enabled', true),
              track_threshold: parseInt(getValue('album_save_background_threshold', '40')) || 0
            }
          )
        }
      ),
      // ⚠️ MERGED over pageConfig at the section AND nested-block level.
      // ``downloads.matching`` (min_accept_score / top_n_candidates /
      // early_accept_length_tolerance) is read by the backend but not rendered
      // here — a bare literal deleted it on every save.
      downloads: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.downloads) || {},
        {
        folder: getValue('downloads_folder'),
        external_export_path: getValue('external_export_path'),
        file_name_format: getValue('downloads_file_name_format', '{album_artist}/{year} - {album}/{track_number}. {artist} - {title}'),
        quality_filter: (() => {
          const priorities = [];
          if (getChecked('downloads_quality_allow_mp3_320', true)) priorities.push({ format: 'mp3', bitrate_kbps: 320 });
          if (getChecked('downloads_quality_allow_flac', true)) priorities.push({ format: 'flac', bitrate_kbps: null });
          return Object.assign(
            {},
            ((global.pageConfig && global.pageConfig.downloads
              && global.pageConfig.downloads.quality_filter) || {}),
            {
              enabled: getChecked('downloads_quality_enabled'),
              reject_others: getChecked('downloads_quality_reject_others', true),
              bitrate_tolerance: parseInt(getValue('downloads_quality_bitrate_tolerance', '5')) || 5,
              priorities: priorities
            }
          );
        })(),
        // Re-align imported downloads with the release their queue row names.
        // The `limit` is a cap on QUEUE ROWS examined per run: each release needs
        // a MusicBrainz lookup and that client is rate-limited, so an unbounded
        // first run would crawl. 0 = no cap.
        metadata_heal: Object.assign(
          {},
          ((global.pageConfig && global.pageConfig.downloads
            && global.pageConfig.downloads.metadata_heal) || {}),
          {
            enabled: getChecked('downloads_heal_enabled'),
            run_on_startup: getChecked('downloads_heal_on_startup', true),
            limit: parseInt(getValue('downloads_heal_limit', '200')) || 0
          }
        ),
        // Soulseek search quality: bitrate floor for the first pass + optional
        // low-quality fallback tier (rare releases only exist as 128kbps MP3s).
        quality: Object.assign(
          {},
          (global.pageConfig && global.pageConfig.downloads && global.pageConfig.downloads.quality) || {},
          {
            min_bitrate: parseInt(getValue('downloads_search_min_bitrate', '192')) || 192,
            min_sample_rate: parseInt(getValue('downloads_search_min_sample_rate', '44100')) || 44100,
            min_length_seconds: parseInt(getValue('downloads_search_min_length', '30')) || 30,
            allow_low_quality_fallback: getChecked('downloads_search_quality_fallback'),
            fallback_min_bitrate: parseInt(getValue('downloads_search_fallback_bitrate', '128')) || 128,
            // Container types a download may be accepted in. Only these are
            // offered as matches; anything else is rejected from the queue.
            // An empty array disables the check (accept any type).
            allowed_formats: Array.from(
              document.querySelectorAll('.download-format-check:checked')
            ).map((el) => el.value)
          }
        ),
        conversion: Object.assign(
          {},
          ((global.pageConfig && global.pageConfig.downloads
            && global.pageConfig.downloads.conversion) || {}),
          {
            enabled: getChecked('downloads_conversion_enabled'),
            mode: getValue('downloads_conversion_mode', 'flac_to_mp3'),
            mp3_bitrate_kbps: parseInt(getValue('downloads_conversion_mp3_bitrate', '320')) || 320,
            original_handling: getValue('downloads_conversion_original_handling', 'move_to_original'),
            original_subfolder: getValue('downloads_conversion_original_subfolder', 'Original')
          }
        )
        }
      ),
      // Merged over pageConfig: `watcher.navidrome_sync_wait` and any other
      // un-rendered key would otherwise be deleted on every save.
      watcher: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.watcher) || {},
        {
          scan_interval: parseInt(getValue('watcher_scan_interval', '30')) || 30,
          auto_import_enabled: getChecked('watcher_auto_import', true),
          auto_popularity_scan: getChecked('watcher_auto_popularity', true),
          downloads_watcher_enabled: getChecked('watcher_downloads_enabled', true)
        }
      ),
      // Scheduled background jobs (APScheduler).  This section MUST be in the
      // payload: save_config() REPLACES config.yaml wholesale, so a payload
      // without `scheduler:` deletes every interval and the timezone on the
      // next save — which is exactly what used to happen, silently resetting
      // the scheduled library sync / popularity scan to their defaults.
      // Everything this page does not collect is carried across untouched.
      scheduler: Object.assign(
        {},
        _sched,
        {
          jobs: Object.assign(
            {},
            _schedJobs,
            {
              library_sync: Object.assign(
                {},
                _schedJobs.library_sync || {},
                // 0 is legal ("never run on a schedule"), so parseNumber and
                // NOT `|| 360`.
                { interval_minutes: parseNumber('scheduler_library_sync_interval_minutes', 360) }
              ),
              popularity_scan: Object.assign(
                {},
                _schedJobs.popularity_scan || {},
                { interval_minutes: parseNumber('scheduler_popularity_scan_interval_minutes', 1440) }
              ),
              navidrome_import: Object.assign(
                {},
                _schedJobs.navidrome_import || {},
                // 0 is legal ("never import on a schedule"), so parseNumber and
                // NOT `|| 240` — that would turn "off" back into "every 4h".
                { interval_minutes: parseNumber('scheduler_navidrome_import_interval_minutes', 240) }
              )
            }
          )
        }
      ),
      features: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.features) || {},
        {
          retry_scheduler: {
            interval_seconds: parseInt(getValue('retry_scheduler_interval', '60')) || 60,
            auto_start: getChecked('retry_scheduler_enabled', true)
          },
          download_queue_cleanup_scheduler: {
            enabled: getChecked('queue_cleanup_scheduler_enabled', true),
            interval_minutes: parseInt(getValue('queue_cleanup_scheduler_interval_minutes', '60')) || 60
          },
          downloads_duplicate_cleanup: {
            delete_duplicate_files: getChecked('downloads_delete_duplicate_files', true),
            prune_empty_folders: getChecked('downloads_prune_empty_folders', true)
          },
          mature_track_min_age_years: parseInt(getValue('mature_track_min_age_years', '2')) || 2,
          // How many abandoned artists may still be winding down before the
          // full scan waits for them. 0 = never wait, so it is NOT guarded
          // with `|| 1` (that would turn "never wait" back into "wait for 1").
          full_scan_max_abandoned_workers: (() => {
            const raw = parseInt(getValue('pop_max_abandoned_workers', '1'), 10);
            return Number.isFinite(raw) ? Math.max(0, raw) : 1;
          })(),
          daily_musicbrainz_release_scan_enabled: getChecked('daily_musicbrainz_release_scan_enabled', true),
          daily_musicbrainz_release_lookback_days: parseInt(getValue('daily_musicbrainz_release_lookback_days', '42')) || 42,
          daily_musicbrainz_release_lookahead_days: parseInt(getValue('daily_musicbrainz_release_lookahead_days', '120')) || 120,
          daily_musicbrainz_release_max_artists: parseInt(getValue('daily_musicbrainz_release_max_artists', '5000')) || 5000,
          daily_musicbrainz_release_per_artist_limit: parseInt(getValue('daily_musicbrainz_release_per_artist_limit', '100')) || 100,
          daily_musicbrainz_release_global_limit: parseInt(getValue('daily_musicbrainz_release_global_limit', '50')) || 0,
          upcoming_releases_scan_enabled: getChecked('upcoming_releases_scan_enabled', true),
          upcoming_releases_purge_days: parseInt(getValue('upcoming_releases_purge_days', '30')) || 30,
          // parseNumber, NOT `parseInt(...) || 28`: 0 is a legitimate value here
          // ("show nothing older / nothing future-dated") and `||` would replace
          // it with the default. parseNumber only falls back on NaN.
          upcoming_releases_lookback_days: parseNumber('upcoming_releases_lookback_days', 28),
          upcoming_releases_lookahead_days: parseNumber('upcoming_releases_lookahead_days', 14)
        },
        collectFeatureFieldOverrides()
      ),
      single_detection: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.single_detection) || {},
        {
          zscore_high_threshold: parseFloat(getValue('zscore_high_threshold', '1.0')) || 1.0,
          zscore_medium_threshold: parseFloat(getValue('zscore_medium_threshold', '0.6')) || 0.6,
          star_epsilon_score_points: parseFloat(getValue('star_epsilon_score_points', '0.5')) || 0.5,
          artist_top_percentile: parseFloat(getValue('sd_artist_pct', '0.10')) || 0.10,
          artist_top_percentile_large: parseFloat(getValue('sd_artist_pct_large', '0.25')) || 0.25,
          artist_catalog_large_threshold: parseInt(getValue('sd_artist_pct_large_threshold', '30'), 10) || 30,
          artist_medium_bump_percentile: parseFloat(getValue('sd_artist_medium_pct', '0.20')) || 0.20,
          artist_top_percentile_force_5_star: parseFloat(getValue('sd_force_5star_pct', '0.03')) || 0,
          artist_top_percentile_force_4_star: parseFloat(getValue('sd_force_4star_pct', '0.10')) || 0,
          listener_5star_z_threshold: parseFloat(getValue('listener_5star_z_threshold', '1.0')) || 1.0,
          always_check_discogs_video: getChecked('always_check_discogs_video', false),
          single_boost: parseFloat(getValue('single_boost', '1.15')) || 1.15,
          metadata_score_floor: parseFloat(getValue('metadata_score_floor', '5.0')) || 5.0,
          live_weight_penalty: parseFloat(getValue('live_weight_penalty', '0.5')) || 0.5,
          instrumental_weight_penalty: parseFloat(getValue('instrumental_weight_penalty', '0.8')) || 0.8,
          live_4star_requires_single: getChecked('live_4star_requires_single', true),
          single_organic_floor_score: parseFloat(getValue('single_organic_floor_score', '45.0')) || 45.0,
          single_organic_floor_listeners: parseFloat(getValue('single_organic_floor_listeners', '1000')) || 1000,
          log_ratio_enabled: getChecked('log_ratio_enabled', true),
          log_ratio_divergence_threshold: parseFloat(getValue('log_ratio_divergence_threshold', '0.85')) || 0.85,
          log_ratio_reject_lf_min_lb: parseInt(getValue('log_ratio_reject_lf_min_lb', '50'), 10) || 50,
          log_ratio_reject_lb_min_lf: parseInt(getValue('log_ratio_reject_lb_min_lf', '100'), 10) || 100,
          interlude_lb_outlier_enabled: getChecked('interlude_lb_outlier_enabled', true),
          interlude_lb_max_duration_s: parseInt(getValue('interlude_lb_max_duration_s', '180'), 10) || 180,
          interlude_lb_ratio_factor: parseFloat(getValue('interlude_lb_ratio_factor', '3.0')) || 3.0,
          interlude_lb_min_count: parseInt(getValue('interlude_lb_min_count', '500'), 10) || 500,
          // Various Artists compilation guard. Without these two the checkboxes
          // would appear to save and then silently revert on reload — the same
          // class of bug as every other field omitted from this object.
          compilation_tracklist_guard: getChecked('compilation_tracklist_guard', true),
          compilation_tracklist_floor: parseFloat(getValue('compilation_tracklist_floor', '0.6')) || 0.6,
          star_5: {
            album_z: parseNumber('star5_album_z', 1.0),
            artist_z: parseNumber('star5_artist_z', 1.2)
          },
          star_4: {
            album_z: parseNumber('star4_album_z', 0.5),
            artist_z: parseNumber('star4_artist_z', 1.0)
          },
          star_3: {
            album_z: parseNumber('star3_album_z', -0.5)
          },
          star_2: {
            album_z: parseNumber('star2_album_z', -1.2)
          },
          album_scaling: {
            peak_catalog_top_pct: parseFloat(getValue('era_peak_catalog_top_pct', '0.20')) || 0.20,
            peak_album_top_n: parseInt(getValue('era_peak_album_top_n', '3')) || 3,
            peak_max_5star_slots: parseInt(getValue('era_peak_max_5star_slots', '4')) || 4,
            solid_catalog_top_pct: parseFloat(getValue('era_solid_catalog_top_pct', '0.15')) || 0.15,
            solid_album_top_n: parseInt(getValue('era_solid_album_top_n', '3')) || 3,
            solid_max_5star_slots: parseInt(getValue('era_solid_max_5star_slots', '3')) || 3,
            minor_catalog_top_pct: parseFloat(getValue('era_minor_catalog_top_pct', '0.10')) || 0.10,
            minor_album_top_n: parseInt(getValue('era_minor_album_top_n', '3')) || 3,
            minor_max_5star_slots: parseInt(getValue('era_minor_max_5star_slots', '2')) || 2,
            peak_era_min_ratio: parseFloat(getValue('peak_era_min_ratio', '0.75')) || 0.75,
            solid_era_min_ratio: parseFloat(getValue('solid_era_min_ratio', '0.40')) || 0.40,
            penalty_min_age_years: parseNumber('album_penalty_min_age_years', 2),
            penalty_min_catalogue_albums: parseNumber('album_penalty_min_catalogue_albums', 3),
            penalty_min_catalogue_tracks: parseNumber('album_penalty_min_catalogue_tracks', 30),
            penalty_minor_max_5star_slots: parseNumber('album_penalty_minor_max_5star_slots', 1),
            penalty_minor_max_4star_slots: parseNumber('album_penalty_minor_max_4star_slots', 2)
          },
          // The album RATIO standout gate — the "shape of popularity" 5★ test.
          // Every field must be listed or it saves, appears to work, then
          // silently reverts on reload (the same bug class as omitting a field
          // from any other payload object here).
          album_ratio_standout: {
            enabled: getChecked('album_ratio_standout_enabled', true),
            runner_up_min: parseFloat(getValue('album_ratio_runner_up_min', '1.5')) || 1.5,
            median_min: parseFloat(getValue('album_ratio_median_min', '3.0')) || 3.0,
            floor_min: parseFloat(getValue('album_ratio_floor_min', '10.0')) || 10.0,
            min_passed: parseInt(getValue('album_ratio_min_passed', '3'), 10) || 3,
            live_runner_up_min: parseFloat(getValue('album_ratio_live_runner_up_min', '1.5')) || 1.5,
            live_median_min: parseFloat(getValue('album_ratio_live_median_min', '2.0')) || 2.0,
            live_floor_min: parseFloat(getValue('album_ratio_live_floor_min', '5.0')) || 5.0,
            live_min_passed: parseInt(getValue('album_ratio_live_min_passed', '2'), 10) || 2
          },
          // Compilation rating against the artist's ONLINE catalogue. Used only
          // when the local library is too thin to rank a credited artist's
          // tracks (the soundtrack / Various Artists case), where an artist's
          // global #1 otherwise cannot be told apart from filler.
          compilation_online_catalogue: {
            enabled: getChecked('compilation_online_catalogue_enabled', true),
            min_local_catalogue: parseInt(getValue('compilation_online_min_local_catalogue', '5'), 10) || 5,
            min_catalogue_size: parseInt(getValue('compilation_online_min_catalogue_size', '5'), 10) || 5,
            rank_percentile_5star: parseFloat(getValue('compilation_online_rank_percentile_5star', '0.02')) || 0.02,
            rank_percentile_4star: parseFloat(getValue('compilation_online_rank_percentile_4star', '0.10')) || 0.10,
            rank_percentile_3star: parseFloat(getValue('compilation_online_rank_percentile_3star', '0.35')) || 0.35,
            rank_percentile_2star: parseFloat(getValue('compilation_online_rank_percentile_2star', '0.65')) || 0.65,
            // The two absolute guards. Read with an explicit finite check
            // rather than ``|| default``: 0 is a MEANINGFUL value here (it
            // disables the guard), and ``0 || 55`` would silently restore the
            // default the user just turned off.
            top_tier_min_score: (function () { var v = parseFloat(getValue('compilation_online_top_tier_min_score', '55')); return isFinite(v) ? v : 55; })(),
            top_tier_min_listeners: (function () { var v = parseInt(getValue('compilation_online_top_tier_min_listeners', '250000'), 10); return isFinite(v) ? v : 250000; })(),
            high_tier_min_score: (function () { var v = parseFloat(getValue('compilation_online_high_tier_min_score', '45')); return isFinite(v) ? v : 45; })(),
            high_tier_min_listeners: (function () { var v = parseInt(getValue('compilation_online_high_tier_min_listeners', '1000'), 10); return isFinite(v) ? v : 1000; })(),
            standout_floor_percentile: (function () { var v = parseFloat(getValue('compilation_online_standout_floor_percentile', '0.10')); return isFinite(v) ? v : 0.10; })(),
            standout_floor_stars: (function () { var v = parseInt(getValue('compilation_online_standout_floor_stars', '4'), 10); return isFinite(v) ? v : 4; })()
          },
          album_star_curve: {
            enabled: getChecked('album_star_curve_enabled', false),
            curve_5star_percentile: (function () { var v = parseFloat(getValue('album_star_curve_curve_5star_percentile', '0.85')); return isFinite(v) ? v : 0.85; })(),
            curve_4star_percentile: (function () { var v = parseFloat(getValue('album_star_curve_curve_4star_percentile', '0.65')); return isFinite(v) ? v : 0.65; })(),
            curve_3star_percentile: (function () { var v = parseFloat(getValue('album_star_curve_curve_3star_percentile', '0.35')); return isFinite(v) ? v : 0.35; })(),
            curve_2star_percentile: (function () { var v = parseFloat(getValue('album_star_curve_curve_2star_percentile', '0.12')); return isFinite(v) ? v : 0.12; })(),
            catalogue_cap_5star: (function () { var v = parseFloat(getValue('album_star_curve_catalogue_cap_5star', '0.85')); return isFinite(v) ? v : 0.85; })(),
            catalogue_cap_4star: (function () { var v = parseFloat(getValue('album_star_curve_catalogue_cap_4star', '0.60')); return isFinite(v) ? v : 0.60; })(),
            catalogue_cap_3star: (function () { var v = parseFloat(getValue('album_star_curve_catalogue_cap_3star', '0.30')); return isFinite(v) ? v : 0.30; })(),
            catalogue_cap_2star: (function () { var v = parseFloat(getValue('album_star_curve_catalogue_cap_2star', '0.10')); return isFinite(v) ? v : 0.10; })(),
            five_star_min_listeners: (function () { var v = parseInt(getValue('album_star_curve_five_star_min_listeners', '0'), 10); return isFinite(v) ? v : 0; })(),
            min_album_tracks: (function () { var v = parseInt(getValue('album_star_curve_min_album_tracks', '3'), 10); return isFinite(v) ? v : 3; })()
          },
          // Live-album rating model. Merged over pageConfig so the sub-block
          // survives even when the UI is older than the config file.
          live_album_scaling: Object.assign(
            {},
            ((global.pageConfig && global.pageConfig.single_detection
              && global.pageConfig.single_detection.live_album_scaling) || {}),
            {
              enabled: getChecked('live_album_scaling_enabled', true),
              mode: getValue('live_album_scaling_mode', 'artist_and_album') || 'artist_and_album',
              max_stars: (function () { var v = parseInt(getValue('live_album_scaling_max_stars', '3'), 10); return isFinite(v) ? v : 3; })(),
              artist_z_star5: (function () { var v = parseFloat(getValue('live_album_scaling_artist_z_star5', '1.50')); return isFinite(v) ? v : 1.50; })(),
              artist_z_star4: (function () { var v = parseFloat(getValue('live_album_scaling_artist_z_star4', '1.00')); return isFinite(v) ? v : 1.00; })(),
              artist_z_star3: (function () { var v = parseFloat(getValue('live_album_scaling_artist_z_star3', '-0.25')); return isFinite(v) ? v : -0.25; })(),
              artist_z_star2: (function () { var v = parseFloat(getValue('live_album_scaling_artist_z_star2', '-1.20')); return isFinite(v) ? v : -1.20; })(),
              album_z_gate: (function () { var v = parseFloat(getValue('live_album_scaling_album_z_gate', '2.00')); return isFinite(v) ? v : 2.00; })(),
              promote_artist_z_min: (function () { var v = parseFloat(getValue('live_album_scaling_promote_artist_z_min', '0.50')); return isFinite(v) ? v : 0.50; })(),
              min_catalogue: (function () { var v = parseInt(getValue('live_album_scaling_min_catalogue', '8'), 10); return isFinite(v) ? v : 8; })(),
              max_5star_slots: (function () { var v = parseInt(getValue('live_album_scaling_max_5star_slots', '1'), 10); return isFinite(v) ? v : 1; })(),
              max_4star_slots: (function () { var v = parseInt(getValue('live_album_scaling_max_4star_slots', '2'), 10); return isFinite(v) ? v : 2; })(),
              track_fraction: (function () { var v = parseFloat(getValue('live_album_scaling_track_fraction', '0.60')); return isFinite(v) ? v : 0.60; })()
            }
          ),
          star_resync: {
            enabled: getChecked('star_resync_enabled', true),
            write_file_tags: getChecked('star_resync_write_file_tags', true),
            sync_navidrome: getChecked('star_resync_sync_navidrome', true),
            albums_per_batch: (function () { var v = parseInt(getValue('star_resync_albums_per_batch', '25'), 10); return isFinite(v) && v > 0 ? v : 25; })()
          },
          // ⚠️ Read by ``get_compilation_ladder_config`` (helpers/config_helpers.py).
          // The six inputs render in this tree, but without this block the value
          // never reached the payload and every save left the stored ladder
          // untouched (or reset it). Kept identical to static/js/config.js.
          compilation_ladder: {
            enabled: getChecked('compilation_ladder_enabled', false) ? 1 : 0,
            catalogue_is_cap_only: getChecked('compilation_ladder_catalogue_is_cap_only', true) ? 1 : 0,
            five_star_listeners: (function () { var v = parseFloat(getValue('compilation_ladder_five_star_listeners', '900000')); return isFinite(v) ? v : 900000; })(),
            four_star_listeners: (function () { var v = parseFloat(getValue('compilation_ladder_four_star_listeners', '120000')); return isFinite(v) ? v : 120000; })(),
            three_star_listeners: (function () { var v = parseFloat(getValue('compilation_ladder_three_star_listeners', '15000')); return isFinite(v) ? v : 15000; })(),
            two_star_listeners: (function () { var v = parseFloat(getValue('compilation_ladder_two_star_listeners', '2000')); return isFinite(v) ? v : 2000; })()
          }
        }
      ),
      rating_v2: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.rating_v2) || {},
        {
          enabled: getChecked('rating_v2_enabled', true),
          provider: { name: getValue('rating_v2_provider', 'listenbrainz') || 'listenbrainz' },
          signal: {
            listens_weight: parseNumber('rating_v2_listens_weight', 0.70),
            users_weight: parseNumber('rating_v2_users_weight', 0.30),
            transform: 'log1p'
          },
          coverage: {
            artist_min: parseNumber('rating_v2_artist_coverage', 0.70),
            album_min: parseNumber('rating_v2_album_coverage', 0.70),
            album_tracks_min: parseInt(getValue('rating_v2_album_tracks_min', '3'), 10) || 3,
            minimum_catalogue_tracks: parseInt(getValue('rating_v2_min_catalogue_tracks', '8'), 10) || 8,
            preserve_existing_below_coverage: getChecked('rating_v2_preserve_below_coverage', true)
          },
          age_normalisation: {
            enabled: getChecked('rating_v2_age_enabled', true),
            method: getValue('rating_v2_age_method', 'rolling_cohort_median') || 'rolling_cohort_median',
            minimum_tracks: parseInt(getValue('rating_v2_age_minimum_tracks', '100'), 10) || 100,
            windows_days: (getValue('rating_v2_age_windows', '60,180,365,730') || '60,180,365,730')
              .split(',').map((v) => parseInt(v.trim(), 10)).filter((v) => Number.isFinite(v) && v > 0)
          },
          scoring: {
            catalogue_weight: parseNumber('rating_v2_catalogue_weight', 0.65),
            album_weight: parseNumber('rating_v2_album_weight', 0.35)
          },
          five_star: {
            catalogue_standout_min: parseNumber('rating_v2_five_catalogue', 0.90),
            high_single_catalogue_min: parseNumber('rating_v2_five_single', 0.70),
            album_standout_album_min: parseNumber('rating_v2_five_album', 0.80),
            album_standout_catalogue_min: parseNumber('rating_v2_five_album_catalogue', 0.70),
            weak_album_catalogue_min: parseNumber('rating_v2_five_weak_album_catalogue', 0.90),
            slots_normal: parseInt(getValue('rating_v2_five_slots', '3'), 10) || 0,
            slots_peak: parseInt(getValue('rating_v2_five_slots_peak', '4'), 10) || 0,
            fill_slots: getChecked('rating_v2_five_fill_slots', false)
          },
          four_star: {
            catalogue_min: parseNumber('rating_v2_four_catalogue', 0.60),
            album_min: parseNumber('rating_v2_four_album', 0.60),
            single_catalogue_min: parseNumber('rating_v2_four_single', 0.60),
            single_alternate_catalogue_min: parseNumber('rating_v2_four_single_alt_catalogue', 0.50),
            single_alternate_album_min: parseNumber('rating_v2_four_single_alt_album', 0.80)
          },
          base_curve: {
            star_5_candidate: parseNumber('rating_v2_curve_five', 0.80),
            star_4_candidate: parseNumber('rating_v2_curve_four', 0.65),
            star_3: parseNumber('rating_v2_curve_three', 0.35),
            star_2: parseNumber('rating_v2_curve_two', 0.12)
          },
          upper_tier_limits: {
            track_bands: getValue('rating_v2_track_bands', '3-5:2,6-8:3,9-12:5,13-16:6,17-20:8'),
            large_album_min_tracks: parseInt(getValue('rating_v2_large_min', '21'), 10) || 21,
            large_album_ratio: parseNumber('rating_v2_large_ratio', 0.40),
            large_album_maximum: parseInt(getValue('rating_v2_large_max', '10'), 10) || 0,
            single_exceptions: parseInt(getValue('rating_v2_single_exceptions', '2'), 10) || 0,
            single_exceptions_enabled: getChecked('rating_v2_single_exceptions_enabled', true)
          },
          live: {
            version_sensitive_matching: getChecked('rating_v2_live_matching', true),
            max_stars: parseInt(getValue('rating_v2_live_max_stars', '4'), 10) || 4,
            star_penalty: parseInt(getValue('rating_v2_live_penalty', '1'), 10) || 0,
            canonical_live_allows_unlimited: getChecked('rating_v2_live_canonical_unlimited', true),
            override_five_catalogue_min: parseNumber('rating_v2_live_override_five', 0.70),
            override_four_catalogue_min: parseNumber('rating_v2_live_override_four', 0.60),
            override_four_album_min: parseNumber('rating_v2_live_override_four_album', 0.50)
          },
          compilations: Object.assign(
            {},
            ((global.pageConfig && global.pageConfig.rating_v2
              && global.pageConfig.rating_v2.compilations) || {}),
            {
              actual_track_artist_catalogue: getChecked('rating_v2_comp_actual_artist', true),
              inherit_canonical_rating: getChecked('rating_v2_comp_inherit', true),
              generic_may_promote: getChecked('rating_v2_comp_generic_promote', false),
              ranked_enabled: getChecked('rating_v2_comp_ranked', true),
              ranked_max_promotion: parseInt(getValue('rating_v2_comp_ranked_promotion', '1'), 10) || 0,
              ranked_five_star_catalogue_min: parseNumber('rating_v2_comp_ranked_five', 0.60)
            }
          ),
          essential: {
            min_stars: parseInt(getValue('rating_v2_essential_min_stars', '4'), 10) || 4,
            max_tracks: parseInt(getValue('rating_v2_essential_max_tracks', '50'), 10) || 50,
            sort: (getValue('rating_v2_essential_sort', 'catalogue_percentile_desc,stars_desc,album_percentile_desc,adjusted_score_desc,listenbrainz_users_desc') || '')
              .split(',').map((v) => v.trim()).filter(Boolean)
          },
          single_artist_compilations: Object.assign(
            {},
            ((global.pageConfig && global.pageConfig.rating_v2
              && global.pageConfig.rating_v2.single_artist_compilations) || {}),
            {
              enabled: getChecked('rating_v2_sac_enabled', true),
              five_star_catalogue_min: parseNumber('rating_v2_sac_five', 0.70),
              five_star_album_min: parseNumber('rating_v2_sac_five_album', 0.40),
              four_star_catalogue_min: parseNumber('rating_v2_sac_four', 0.40),
              four_star_alternate_catalogue_min: parseNumber('rating_v2_sac_four_alt', 0.30),
              four_star_alternate_album_min: parseNumber('rating_v2_sac_four_alt_album', 0.80)
            }
          ),
          various_artists: Object.assign(
            {},
            ((global.pageConfig && global.pageConfig.rating_v2
              && global.pageConfig.rating_v2.various_artists) || {}),
            {
              enabled: getChecked('rating_v2_va_enabled', true),
              require_album_artist: getValue('rating_v2_va_album_artist', 'Various Artists') || 'Various Artists',
              star_thresholds: {
                star_5: parseNumber('rating_v2_va_star5', 90),
                star_4: parseNumber('rating_v2_va_star4', 70),
                star_3: parseNumber('rating_v2_va_star3', 40),
                star_2: parseNumber('rating_v2_va_star2', 15)
              },
              singles: {
                high_stars: parseInt(getValue('rating_v2_va_high_single', '5'), 10) || 5,
                medium_stars: parseInt(getValue('rating_v2_va_medium_single', '4'), 10) || 4,
                low_use_score: true,
                none_use_score: true
              },
              missing_data: {
                treat_as_zero: false,
                use_canonical_copy: getChecked('rating_v2_va_use_canonical', true),
                preserve_existing: getChecked('rating_v2_va_preserve', true)
              }
            }
          )
        }
      ),
      metadata_update: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.metadata_update) || {},
        {
          album_name_source: getValue('metadata_update_album_name_source', 'dedupe'),
          album_name_update_target: getValue('metadata_update_album_name_target', 'db'),
          apply_during_scan: getValue('metadata_update_apply_during_scan', 'true') !== 'false',
          album_mbid_guard: Object.assign(
            {},
            ((global.pageConfig && global.pageConfig.metadata_update && global.pageConfig.metadata_update.album_mbid_guard) || {}),
            {
              enabled: getValue('metadata_update_mbid_guard_enabled', 'true') !== 'false',
              min_similarity: parseFloat(getValue('metadata_update_mbid_guard_min_similarity', '0.65')) || 0.65,
              allow_disc_folders: getValue('metadata_update_mbid_guard_allow_disc_folders', 'true') !== 'false'
            }
          ),
          update_on_files: Object.assign(
            {},
            ((global.pageConfig && global.pageConfig.metadata_update && global.pageConfig.metadata_update.update_on_files) || {}),
            {
              album_name: getChecked('metadata_update_field_album_name', false),
              year: getChecked('metadata_update_field_year', false),
              album_artist: getChecked('metadata_update_field_album_artist', false),
              genres: getChecked('metadata_update_field_genres', false),
              cover_art: getChecked('metadata_update_field_cover_art', false),
              lyrics: getChecked('metadata_update_field_lyrics', false)
            }
          )
        }
      ),
      popularity: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.popularity) || {},
        {
          weights: {
            lastfm: parseFloat(getValue('pop_weight_lastfm', '0.55')) || 0.55,
            listenbrainz: parseFloat(getValue('pop_weight_listenbrainz', '0.35')) || 0.35,
            age: parseFloat(getValue('pop_weight_age', '0.10')) || 0.10
          },
          // THE single scan-timeout knob: the per-album and per-artist
          // budgets are derived from it (track_timeout * track count, plus
          // fixed overhead for the artist). 0 DISABLES the whole safety net,
          // so this is NOT guarded with `|| 30` — that would turn the
          // "disabled" value back into the default.
          track_timeout_seconds: (() => {
            const raw = parseInt(getValue('pop_track_timeout_seconds', '30'), 10);
            return Number.isFinite(raw) ? Math.max(0, raw) : 30;
          })(),
          scan_threads: parseInt(getValue('pop_scan_threads', '4'), 10) || 4,
          prefetch_budget_seconds: parseInt(getValue('pop_prefetch_budget_seconds', '360'), 10) || 360,
          // ⚠️ Read by ``get_velocity_scoring_config`` (popularity_config.py).
          // Emitted here so the opt-in velocity / collision terms are reachable
          // from this tree, identical to static/js/config.js. Off by default.
          velocity: {
            enabled: getChecked('pop_velocity_enabled', false),
            weight: (function () { var v = parseFloat(getValue('pop_velocity_weight', '0.0')); return isFinite(v) ? Math.max(0, Math.min(1, v)) : 0.0; })(),
            collision_damping: (function () { var v = parseFloat(getValue('pop_velocity_collision_damping', '0.88')); return isFinite(v) ? Math.max(0, Math.min(1, v)) : 0.88; })(),
            collision_min_listens: (function () { var v = parseInt(getValue('pop_velocity_collision_min_listens', '50000'), 10); return isFinite(v) ? Math.max(0, v) : 50000; })()
          }
        }
      ),
      // Library-search behaviour. Merged over pageConfig so the sibling
      // ``search.strip_keywords`` (written by the Search Filters card) survives —
      // ``save_config`` writes this section verbatim.
      search: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.search) || {},
        {
          fuzzy: Object.assign(
            {},
            ((global.pageConfig && global.pageConfig.search && global.pageConfig.search.fuzzy) || {}),
            { enabled: getChecked('search_fuzzy_enabled', true) }
          )
        }
      ),
      statistics: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.statistics) || {},
        {
          exclude_from_median_below_seconds: parseFloat(getValue('statistics_exclude_below_seconds', '60')) || 0,
          short_track_star_cap: {
            enabled: getChecked('short_track_star_cap_enabled', true),
            max_duration_seconds: parseFloat(getValue('short_track_star_cap_max_duration_seconds', '70')) || 0,
            max_stars: parseInt(getValue('short_track_star_cap_max_stars', '2'), 10) || 2
          }
        }
      ),
      filters: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.filters) || {},
        {
          exclude_title_regex: getValue('statistics_exclude_title_regex', '')
        }
      ),
      tagging: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.tagging) || {},
        {
          write_tags_to_file: getChecked('tagging_write_enabled', true),
          skip_unchanged_ratings: getChecked('tagging_skip_unchanged', true),
          sync_album_tags_on_scan: getChecked('tagging_sync_album_scan', true),
          write_options: {
            ratings_only: getChecked('tagging_ratings_only', false),
            fill_missing_only: getChecked('tagging_fill_missing_only', false),
            embed_lyrics: getChecked('tagging_embed_lyrics', false)
          },
          preserve_file_timestamps: getChecked('tagging_preserve_timestamps', true),
          // Queue file tag writes onto a worker pool instead of blocking the
          // scan. Read by ``get_tagging_config``; the live tree emits it too.
          defer_file_writes: getChecked('tagging_defer_writes', true)
        }
      ),
      genres: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.genres) || {},
        {
          min_weight: parseFloat(getValue('genre_min_weight', '0.25')) ?? 0.25,
          junk_filter: getChecked('genre_junk_filter', true),
          weights: {
            musicbrainz: parseFloat(getValue('genre_weight_musicbrainz', '0.40')) || 0.40,
            discogs: parseFloat(getValue('genre_weight_discogs', '0.25')) || 0.25,
            audiodb: parseFloat(getValue('genre_weight_audiodb', '0.20')) || 0.20,
            essentia: parseFloat(getValue('genre_weight_essentia', '0.20')) || 0.20,
            lastfm: parseFloat(getValue('genre_weight_lastfm', '0.10')) || 0.10,
            listenbrainz: parseFloat(getValue('genre_weight_listenbrainz', '0.15')) || 0.15,
            navidrome: parseFloat(getValue('genre_weight_navidrome', '0.00')) || 0,
            manual: parseFloat(getValue('genre_weight_manual', '0.30')) || 0.30
          },
          synonyms: (() => {
            const synonyms = {};
            getValue('genre_synonyms', '').split('\n').forEach((line) => {
              const colonIndex = line.indexOf(':');
              if (colonIndex > 0) {
                const from = line.slice(0, colonIndex).trim().toLowerCase();
                const to = line.slice(colonIndex + 1).trim().toLowerCase();
                if (from && to) {
                  synonyms[from] = to;
                }
              }
            });
            return synonyms;
          })(),
          // The canonical selection engine. Carried through Object.assign so any
          // key the page does not render (keep_together / conditional_keep, which
          // are list-shaped and awkward in a form) survives a save instead of
          // being dropped.
          selection: collectGenreSelectionConfig(),
          // The genre RE-EVALUATION / Playlist Resync file behaviour. Read by
          // ``genre_resync_service._resync_tag_options``. Only changed files are
          // retagged; the rescan is a normal (quick) Navidrome scan.
          resync: Object.assign(
            {},
            (global.pageConfig && global.pageConfig.genres && global.pageConfig.genres.resync) || {},
            {
              write_file_tags: getChecked('genre_resync_write_file_tags', true),
              sync_navidrome: getChecked('genre_resync_sync_navidrome', true),
            }
          )
        }
      ),
      // ⚠️ MERGED over pageConfig, per service. ``save_config`` replaces the
      // whole section, and ``get_config`` populates ``lastfm.api_secret`` from
      // the env/legacy key — a bare literal here DELETED that secret on every
      // save. Any un-rendered sibling (e.g. a spotify block) now survives too.
      api_integrations: (() => {
        const _api = (global.pageConfig && global.pageConfig.api_integrations) || {};
        return Object.assign({}, _api, {
          lastfm: Object.assign({}, _api.lastfm || {}, {
            enabled: getChecked('api_lastfm_enabled'),
            api_key: getValue('api_lastfm_api_key')
          }),
          listenbrainz: Object.assign({}, _api.listenbrainz || {}, {
            enabled: getChecked('api_listenbrainz_enabled'),
            token: getValue('api_listenbrainz_token')
          }),
          discogs: Object.assign({}, _api.discogs || {}, {
            enabled: getChecked('api_discogs_enabled'),
            token: getValue('api_discogs_token')
          }),
          musicbrainz: Object.assign({}, _api.musicbrainz || {}, {
            enabled: getChecked('api_musicbrainz_enabled', true)
          }),
          audiodb: Object.assign({}, _api.audiodb || {}, {
            enabled: getChecked('api_audiodb_enabled'),
            api_key: getValue('api_audiodb_api_key')
          }),
          // Billable third-party image API. Only used by the Top Genre playlist
          // covers (playlists.genre_playlist_ai_cover_enabled).
          gemini: Object.assign({}, _api.gemini || {}, {
            enabled: getChecked('api_gemini_enabled'),
            api_key: getValue('api_gemini_api_key'),
            model: getValue('api_gemini_model', 'gemini-2.5-flash-image') || 'gemini-2.5-flash-image'
          })
        });
      })(),
      strip_parentheses_filters: Array.from(document.querySelectorAll('#stripKeywordsList .badge'))
        .map((badge) => badge.childNodes[0].textContent.trim())
        .filter(Boolean),
      upcoming_releases: {
        sources: (window.getUpcomingSourcesForSave || (() => []))(),
      },
      essentia: {
        script_path: getValue('essentia_script_path'),
        models_dir: getValue('essentia_models_dir'),
        mood_threshold: parseFloat(getValue('essentia_mood_threshold', '0.005')) || 0.005,
        per_file_timeout: parseInt(getValue('essentia_per_file_timeout', '300')) || 300,
        json_output_dir: getValue('essentia_json_output_dir'),
        tag_moods: getChecked('essentia_tag_moods', true),
        parse_json_features: getChecked('essentia_parse_json_features', true),
        delete_json_after_import: getChecked('essentia_delete_json_after_import', true),
        tag_genres: getChecked('essentia_tag_genres'),
        num_genres: parseInt(getValue('essentia_num_genres', '3')) || 3,
        genre_threshold: parseFloat(getValue('essentia_genre_threshold', '15')) || 15.0,
        genre_format: getValue('essentia_genre_format', 'parent_child')
      }
    };
    // Legacy feature keys have no readers in the current codebase — never
    // persist them (they were previously re-saved from pageConfig on every save).
    LEGACY_FEATURE_KEYS.forEach((key) => delete config.features[key]);
    return config;
  }

  // ── Save (preserved section labels, rebuilt save flow) ──────────────────

  const SECTION_LABELS = {
    navidrome_users: 'Music Users',
    matching: 'Track Matching',
    logging: 'Logging',
    slskd: 'slskd / Soulseek',
    wikidata: 'Artist Biography',
    queue: 'Queue Matching',
    lastfm: 'Last.fm Advanced',
    filesystem: 'File System',
    playlists: 'Essential Playlists',
    downloads: 'Downloads',
    watcher: 'Automation Services',
    features: 'Features & Schedulers',
    single_detection: 'Single Detection & Star Ratings',
    rating_v2: 'Rating Engine V2',
    popularity: 'Popularity Weights',
    tagging: 'File Metadata (Tag Writing)',
    genres: 'Genre Aggregation',
    api_integrations: 'API Integrations',
    strip_parentheses_filters: 'Search Filters',
    upcoming_releases: 'Upcoming Releases Sources',
    essentia: 'Essentia Mood & Genre Scan',
  };

  function summarizeChangedSections(nextConfig, prevConfig) {
    const changed = [];
    const prev = prevConfig || {};
    Object.keys(nextConfig || {}).forEach((key) => {
      if (JSON.stringify(nextConfig[key] ?? null) !== JSON.stringify(prev[key] ?? null)) {
        changed.push(SECTION_LABELS[key] || key);
      }
    });
    return changed;
  }

  function validateNumericBounds() {
    const problems = [];
    document.querySelectorAll('#configForm input[type="number"]').forEach((input) => {
      if (!input.value && !input.required) return;
      const val = parseFloat(input.value);
      if (Number.isNaN(val)) return;
      const min = input.min !== '' && input.min != null ? parseFloat(input.min) : null;
      const max = input.max !== '' && input.max != null ? parseFloat(input.max) : null;
      const labelEl = input.closest('.col-12, .col-md-3, .col-md-4, .col-md-6, .col-sm-6, .col-lg-3, .col-lg-4, .col-6')?.querySelector('label');
      const label = (labelEl ? labelEl.textContent.trim() : input.id || 'field').replace(/\s+/g, ' ');
      if (min != null && val < min) problems.push(`${label}: ${val} is below the minimum ${min}`);
      if (max != null && val > max) problems.push(`${label}: ${val} exceeds the maximum ${max}`);
    });
    return problems;
  }

  function saveConfig() {
    const saveBtn = document.getElementById('saveBtn');
    if (!saveBtn) {
      showToast('Error', 'Save button not found in DOM', 'error');
      return;
    }

    // Collection must be guarded: a missing input or malformed field throws
    // before the request starts. withBusy restores the button in a finally,
    // so the old 60s "safetyReset" timer is no longer needed.
    let config;
    try {
      config = buildConfigObject();
    } catch (err) {
      console.error('[saveConfig] buildConfigObject failed:', err);
      showToast('Error', 'Could not collect config: ' + (err && err.message ? err.message : err), 'error');
      return;
    }

    // Client-side bounds check before the payload hits the server — an
    // out-of-range value would otherwise be silently clamped by the backend
    // or reject the whole save.
    const numericProblems = validateNumericBounds();
    if (numericProblems.length > 0) {
      showToast('Error', 'Please fix these values: ' + numericProblems.join(' • '), 'error');
      return;
    }

    const url = document.querySelector('form#configForm')?.dataset?.saveUrl || '/config/save-json';

    return global.buttonState.withBusy(saveBtn, 'Saving…', async () => {
      try {
        const data = await global.api.postJson(url, config, { timeoutMs: SAVE_TIMEOUT_MS });

        if (!data.success) {
          showToast('Error', data.error || 'Failed to save configuration', 'error');
          return;
        }

        const changed = summarizeChangedSections(config, global.pageConfig);
        showToast('Success', changed.length
          ? 'Configuration saved — updated: ' + changed.join(', ')
          : 'Configuration saved (no sections changed)', 'success');

        // Becomes the baseline for the next save's change summary.
        global.pageConfig = config;
        // The page now reflects what is stored, so re-baseline the snapshot and
        // clear the unsaved-changes bar (it compares against the LOADED values,
        // not the shipped defaults, so a recount alone would not clear it).
        if (typeof snapshotConfigLoadedValues === 'function') {
          document.querySelectorAll('#configForm [data-config-loaded]').forEach(function (el) {
            delete el.dataset.configLoaded;
          });
          snapshotConfigLoadedValues();
          refreshConfigDirtyState();
        }
      } catch (error) {
        showToast('Error', error.message || 'Unknown error', 'error');
      }
    });
  }

  // ── Raw YAML editor ───────────────────────────────────────────────────

  async function saveRawYaml() {
    const saveBtn = document.querySelector('#rawYamlModal .btn-primary');
    const content = document.getElementById('config_content').value;
    const url = document.querySelector('#rawYamlModal')?.dataset?.saveUrl || '/config/editor';

    return global.buttonState.withBusy(saveBtn, 'Saving…', async () => {
      try {
        const formData = new FormData();
        formData.append('config_content', content);

        // FormData must not carry an explicit Content-Type — the browser
        // sets the multipart boundary.
        const response = await fetch(url, { method: 'POST', body: formData });

        // The original had NO ok check here, so a 500 reported success and
        // closed the modal on a save that had actually failed.
        if (!response.ok) {
          const text = await response.text().catch(() => '');
          throw new Error(text.slice(0, 200) || `Save failed (HTTP ${response.status})`);
        }

        showToast('Success', 'Configuration saved successfully', 'success');
        const modalEl = document.getElementById('rawYamlModal');
        if (modalEl && global.modal) global.modal.hide(modalEl);
      } catch (error) {
        showToast('Error', error.message, 'error');
      }
    });
  }

  // ── Genre selection engine ────────────────────────────────────────────

  // The canonical-vocabulary engine's settings. Kept separate from the legacy
  // "Source Weights" block because the two engines use different models: the
  // legacy values were tuned for vote counting, these follow provider TRUST.
  function collectGenreSelectionConfig() {
    const entityWeights = {
      track: parseFloat(getValue('genre_entity_track', '1.00')) || 0,
      album: parseFloat(getValue('genre_entity_album', '0.70')) || 0,
      artist: parseFloat(getValue('genre_entity_artist', '0.35')) || 0
    };

    const sourceWeights = {};
    document.querySelectorAll('[id^="genre_sel_weight_"]').forEach(el => {
      const key = el.id.replace('genre_sel_weight_', '');
      const value = parseFloat(el.value);
      if (key && !Number.isNaN(value)) sourceWeights[key] = value;
    });

    const companions = String(getValue('genre_selection_nu_companions', '') || '')
      .split(',')
      .map((value) => value.trim())
      .filter(Boolean);

    // ⚠️ This object REPLACES the whole ``genres.selection`` block on save (the
    // route carries forward only TOP-LEVEL sections, not nested sub-objects), so
    // we start from the EXISTING block and overwrite only what the form surfaces.
    // That keeps backend-read keys the page does not expose from being deleted,
    // and surfaces the collection-policy keys that used to be dropped here.
    const existing = (global.pageConfig && global.pageConfig.genres
      && global.pageConfig.genres.selection) || {};
    const selection = Object.assign({}, existing, {
      enabled: getChecked('genre_selection_enabled', true),
      max_genres: parseInt(getValue('genre_selection_max', '4'), 10) || 4,
      selection_pool: parseInt(getValue('genre_selection_pool', '6'), 10) || 6,
      family_slot_limit: parseInt(getValue('genre_selection_family_limit', '2'), 10) || 2,
      // Collection policy.
      metal_suppresses_rock: getChecked('genre_selection_metal_suppresses_rock', true),
      nu_metal_exception: getChecked('genre_selection_nu_metal_exception', true),
      remove_generic_parents: getChecked('genre_selection_remove_generic_parents', true),
      entity_weights: entityWeights,
      source_weights: sourceWeights,
      thresholds: Object.assign({}, existing.thresholds || {}, {
        first: parseFloat(getValue('genre_threshold_first', '0.60')) || 0,
        second: parseFloat(getValue('genre_threshold_second', '0.45')) || 0,
        third: parseFloat(getValue('genre_threshold_third', '0.35')) || 0
      }),
      relative_floor: parseFloat(getValue('genre_selection_relative', '0.45')) || 0,
      // Candidate clamp: bounds the pool AFTER classification.
      candidate_clamp: (function () {
        const num = function (id, fallback) {
          const value = parseInt(getValue(id, String(fallback)), 10);
          return Number.isFinite(value) ? value : fallback;
        };
        return Object.assign({}, existing.candidate_clamp || {}, {
          raw_values_per_source: num('genre_clamp_raw_per_source', 20),
          canonical_genres_total: num('genre_clamp_total', 12),
          final_core_genres: num('genre_clamp_final_core', 3),
          markers: num('genre_clamp_markers', 2)
        });
      })(),
      // Dominant-family-change gate.
      dominant_family_change: (function () {
        const groups = parseInt(getValue('genre_family_groups', '2'), 10);
        const margin = parseFloat(getValue('genre_family_margin', '0.25'));
        return Object.assign({}, existing.dominant_family_change || {}, {
          enabled: getChecked('genre_family_enabled', true),
          minimum_track_source_groups: Number.isFinite(groups) ? groups : 2,
          minimum_score_margin: Number.isFinite(margin) ? margin : 0.25,
          require_exact_recording_match: getChecked(
            'genre_family_require_exact', true
          )
        });
      })(),
      prefer_specific_descendant: getChecked('genre_descendant_prefer', true),
      minimum_child_score_ratio: (function () {
        const value = parseFloat(getValue('genre_descendant_ratio', '0.70'));
        return Number.isFinite(value) ? value : 0.70;
      })(),
      prefer_specific_evidence: getChecked('genre_specific_evidence', true),
      existing_tie_break_epsilon: (function () {
        const value = parseFloat(getValue('genre_existing_epsilon', '0.03'));
        return Number.isFinite(value) ? value : 0.03;
      })(),
      parent_support_enabled: getChecked('genre_parent_support', true),
      parent_support_compatibility: (function () {
        const value = parseFloat(getValue('genre_parent_compat', '0.35'));
        return Number.isFinite(value) ? value : 0.35;
      })()
    });
    // Omitted when the box is cleared, so clearing actually takes effect.
    if (companions.length) {
      selection.nu_metal_rock_companions = companions;
    } else {
      delete selection.nu_metal_rock_companions;
    }
    return selection;
  }

  // ── Init ──────────────────────────────────────────────────────────────

  /* Nested playlist settings: a `.setting-subgroup` carries
     `data-playlists-depends-on="<parent input id>"`. When that switch is off the
     group is greyed out and cannot be edited, so a child cannot be configured
     while the thing it configures is disabled. The group stays VISIBLE (nothing
     appears to vanish); only interaction is blocked. */
  function initPlaylistDependentGroups() {
    document.querySelectorAll('[data-playlists-depends-on]').forEach(function (group) {
      const parentId = group.getAttribute('data-playlists-depends-on');
      const parent = document.getElementById(parentId);
      if (!parent) return;
      const apply = function () {
        group.classList.toggle('is-disabled', !parent.checked);
      };
      parent.addEventListener('change', apply);
      apply();
    });
  }

  /* ══════════════════════════════════════════════════════════════════════════
     Config page-wide polish.

     Three behaviours, all additive — no existing id, class or payload key is
     touched, so the collector contract is unchanged:

     1. FIND A SETTING — filters the settings in the ACTIVE tab by label,
        description/help text and placeholder. Cards with no match are hidden;
        section headings that lose every card are hidden too. Escape clears.

     2. CHANGED FROM DEFAULT — any input whose value differs from the
        `placeholder`, which is the documented default on this page, is marked
        and gets a per-field reset arrow. A count appears in the save bar. This
        is what makes an unexpected 200-vs-150 visible without opening every
        card.

     3. UNSAVED CHANGES — the sticky save bar announces how many fields differ
        from what was loaded, so saving is never a guess. Reset on success.
     ══════════════════════════════════════════════════════════════════════════ */
  /* ══════════════════════════════════════════════════════════════════════════
     Config page-wide polish. Additive: no existing id, class or payload key is
     touched, so the collector contract is unchanged.

     TWO SEPARATE BASELINES — do not conflate them:

       SHIPPED DEFAULT (`placeholder` for number/text, `defaultChecked` for
       switches, the `selected` option for selects)  → `.config-field-changed`,
       an amber outline plus a per-field "reset to default" arrow. This is what
       makes a Great-Covers-Max of 200-vs-150 visible without opening the card.

       LOADED SNAPSHOT (whatever the page rendered, i.e. config.yaml) →
       `.config-field-dirty`, counted by the sticky save bar so saving is never
       a guess. A customised install is therefore NOT permanently "unsaved".

     Plus "Find a setting": filters the settings in the ACTIVE tab by label,
     help text and placeholder; section headings that lose every card hide too.
     ══════════════════════════════════════════════════════════════════════════ */
  // ``dataset`` keys are the camelCased form of the attribute name, and assigning
  // a key containing '-' throws (it is a DOMStringMap, not a plain object). The
  // hyphenated string was used as the key here, which threw a SyntaxError from
  // snapshotConfigLoadedValues() — inside the DOMContentLoaded listener, BEFORE
  // every preview button was bound, so all three Preview buttons were dead.
  const CFG_DEFAULT_ATTR = 'configDefault';   // data-config-default
  const CFG_LOADED_ATTR = 'configLoaded';     // data-config-loaded

  function configFieldCurrent(el) {
    if (el.type === 'checkbox') return el.checked ? '1' : '0';
    return el.value;
  }

  function configShippedDefault(el) {
    let def = '';
    if (el.tagName === 'SELECT') {
      const opt = el.querySelector('option[selected]') || el.options[0];
      def = opt ? opt.value : '';
    } else if (el.type === 'checkbox') {
      def = el.defaultChecked ? '1' : '0';
    } else {
      def = el.getAttribute('placeholder') || '';
    }
    if (el.dataset) el.dataset[CFG_DEFAULT_ATTR] = def;
    return def;
  }

  function configNumbersEqual(a, b) {
    const na = parseFloat(a);
    const nb = parseFloat(b);
    if (!Number.isNaN(na) && !Number.isNaN(nb) && String(a).trim() !== '' && String(b).trim() !== '') {
      return na === nb;
    }
    return String(a) === String(b);
  }

  /* Snapshot what the page rendered. Called once, before any interaction, so
     "dirty" means "I changed this", not "my config differs from the default". */
  function snapshotConfigLoadedValues() {
    document.querySelectorAll('#configForm input[id], #configForm select[id], #configForm textarea[id]')
      .forEach(function (el) {
        if (!el.dataset) return;
        if (el.dataset[CFG_LOADED_ATTR] === undefined) {
          el.dataset[CFG_LOADED_ATTR] = configFieldCurrent(el);
        }
      });
  }

  function markConfigField(el) {
    // The nearest card/row gives us a box to outline and hang the reset arrow on.
    const field = el.closest('.input-card, .setting-card, .mb-3') || el.parentElement;
    if (!field) return;

    const shipped = configShippedDefault(el);
    const hasDefault = shipped !== '' || el.type === 'checkbox';
    const current = configFieldCurrent(el);

    const differs = hasDefault && !configNumbersEqual(current, shipped);
    field.classList.toggle('config-field-changed', differs);

    let reset = field.querySelector('.config-field-reset');
    if (differs && !reset) {
      reset = document.createElement('button');
      reset.type = 'button';
      reset.className = 'btn btn-link btn-sm config-field-reset p-0';
      reset.title = 'Reset to the shipped default';
      reset.setAttribute('aria-label', 'Reset this field to the shipped default');
      reset.innerHTML = '<i class="bi bi-arrow-counterclockwise"></i>';
      reset.addEventListener('click', function () {
        if (el.type === 'checkbox') {
          el.checked = shipped === '1';
        } else {
          el.value = shipped;
        }
        el.dispatchEvent(new Event('change', { bubbles: true }));
      });
      field.appendChild(reset);
    } else if (!differs && reset) {
      reset.remove();
    }

    const loaded = el.dataset ? el.dataset[CFG_LOADED_ATTR] : undefined;
    const isDirty = loaded !== undefined && !configNumbersEqual(current, loaded);
    field.classList.toggle('config-field-dirty', isDirty);
  }

  function refreshConfigDirtyState() {
    document.querySelectorAll('#configForm input[id], #configForm select[id], #configForm textarea[id]')
      .forEach(markConfigField);
    // Count from the DOM: markConfigField CLEARS a marker it no longer warrants.
    const dirty = document.querySelectorAll('#configForm .config-field-dirty').length;

    const bar = document.getElementById('configUnsavedState');
    const text = document.getElementById('configUnsavedText');
    if (bar && text) {
      bar.classList.toggle('d-none', dirty === 0);
      text.textContent = dirty === 0
        ? ''
        : dirty + (dirty === 1 ? ' unsaved change' : ' unsaved changes') + ' — save to apply.';
    }
    return dirty;
  }

  function initConfigDirtyTracking() {
    const form = document.getElementById('configForm');
    if (!form) return;
    snapshotConfigLoadedValues();
    const update = function (ev) {
      if (ev && ev.target && ev.target.id) markConfigField(ev.target);
      refreshConfigDirtyState();
    };
    form.addEventListener('change', update);
    form.addEventListener('input', update);
    refreshConfigDirtyState();
  }

  /* ── Find a setting ─────────────────────────────────────────────────────── */
  function initConfigSettingsSearch() {
    const box = document.getElementById('configSettingsSearch');
    if (!box) return;
    const state = document.getElementById('configSettingsSearchState');

    const apply = function () {
      const q = box.value.trim().toLowerCase();
      const pane = document.querySelector('#configTabsContent .tab-pane.active');
      if (!pane) return;

      if (!q) {
        pane.querySelectorAll('.config-search-hidden').forEach(function (c) {
          c.classList.remove('config-search-hidden');
        });
        if (state) { state.classList.add('d-none'); state.textContent = ''; }
        return;
      }

      let shown = 0;
      pane.querySelectorAll('.setting-card, .input-card').forEach(function (row) {
        const hit = (row.textContent || '').toLowerCase().indexOf(q) !== -1;
        row.classList.toggle('config-search-hidden', !hit);
        if (hit) shown += 1;
      });
      // Hide a section heading whose cards all vanished.
      pane.querySelectorAll('h6').forEach(function (h) {
        let n = h.nextElementSibling;
        let any = false;
        while (n && n.tagName !== 'H6') {
          if (n.matches('.setting-card, .input-card, .thresholds-grid')) {
            const hidden = n.classList.contains('config-search-hidden');
            const kidsHidden = n.querySelectorAll('.config-search-hidden').length;
            if (!hidden && kidsHidden === 0) { any = true; break; }
          }
          n = n.nextElementSibling;
        }
        h.classList.toggle('config-search-hidden', !any);
      });
      if (state) {
        state.classList.remove('d-none');
        state.textContent = shown === 0
          ? 'No settings match in this tab.'
          : shown + (shown === 1 ? ' setting shown' : ' settings shown');
      }
    };

    box.addEventListener('input', apply);
    box.addEventListener('keydown', function (e) {
      if (e.key === 'Escape') { box.value = ''; apply(); }
    });
    apply();
  }

  function initConfigPagePolish() {
    initConfigDirtyTracking();
    initConfigSettingsSearch();
  }

  document.addEventListener('DOMContentLoaded', function () {
    initPlaylistDependentGroups();
    initConfigPagePolish();
  });

  global.config = {
    buildConfigObject,
    saveConfig,
    validateNumericBounds,
    summarizeChangedSections,
  };

  // Globals for the inline onclick / onchange handlers in config.html.
  global.saveConfig = saveConfig;
  global.saveRawYaml = saveRawYaml;
  global.setActiveUserContext = setActiveUserContext;
})(window);

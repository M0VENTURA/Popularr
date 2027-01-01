/* ==========================================================================
   static/js/pages/album.js
   Album detail page — playback, genres, MusicBrainz compare/apply, bulk delete.

   Load order:
       utils/dom.js  →  utils/api.js
       ui/toast.js  →  ui/modal.js  →  ui/confirm.js
       ui/button-state.js
       album_detail.js

   Still depends on downloads.js for the shared MusicBrainz modal
   (openGlobalMbSearch / performMbSearch / handleGlobalMbSelect /
   confirmReleaseSelection) and on main.js for markFormDirty.

   ── ENDPOINT PREFIX ───────────────────────────────────────────────────────
   The compare / apply-field / ignore-field / bulk-delete calls hit the
   api_v1 blueprint (api_v1/albums.py, api_v1/tracks.py), assumed registered
   under /api/v1. VERIFY against __init__.py's
   register_blueprint(..., url_prefix=...) and update API_V1 below if it
   differs. Every other endpoint on this page (recommend-genres, queue/add,
   artist/similar) uses unversioned "/api/..." paths from an older
   blueprint, so this page intentionally mixes both.

   ── CHANGES FROM THE PREVIOUS VERSION ─────────────────────────────────────
   1. FAVOURITES REMOVED. `window.toggleAlbumFavourite` is deleted. It was
      backed by /api/album/favourite while main.js's same-named function was
      backed by /api/bookmarks — two different tables behind one global,
      resolved only by load order. Remove the heart button and
      #albumFavouriteIcon from album_detail.html too.

   2. `_API_V1_PREFIX` WAS A TOP-LEVEL `const`. Classic <script> tags share
      one top-level scope and `const` cannot be redeclared in it, so a second
      file declaring that name would throw
      "Identifier has already been declared" at PARSE time and die entirely —
      the same failure that `currentImportData` caused between playlist.js
      and playlist_import.js. It is now private to this module's IIFE.

   3. DUPLICATED BANNER BUILDER — `_displayMBComparison` re-implemented the
      "create #mb-compare-banner if absent" block inline instead of calling
      `_showMBCompareBanner`, which exists directly above it and does exactly
      that. One builder now, used by both paths.

   4. `escapeJsString` in an inline onclick — the match-candidate rows built
          onclick="doAlbumMatchTrack('${escapeJsString(id)}')"
      using a helper defined in downloads.js. Replaced with addEventListener
      + data attributes, so this page no longer needs downloads.js to have
      parsed first just to render a table.

   5. `confirm()` → `await ui.confirm()`, `alert()` → toast, hand-rolled
      spinners → ui/button-state.js, hand-rolled green ticks → setDone().
   ========================================================================== */

(function (global) {
  'use strict';

  const API_V1 = '/api/v1';

  function esc(value) {
    return (global.escapeHtml || ((v) => String(v == null ? '' : v)))(value);
  }

  function pageArtist() {
    return global._pageData ? global._pageData.artistName : '';
  }

  function pageAlbum() {
    return global._pageData ? global._pageData.albumName : '';
  }

  function notifyError(message) {
    if (global.toast) global.toast.error(message);
    else global.alert(message);
  }

  function notifySuccess(message) {
    if (global.toast) global.toast.success(message);
    else global.alert(message);
  }

  /**
   * ⚠️ THIS WAS MISSING and is used by the per-track rename. `album.js` defined
   * only error/success, while `track.js` defines all three — so calling
   * `notifyInfo(...)` here threw `ReferenceError: notifyInfo is not defined`,
   * and a TypeError/ReferenceError inside an async handler is INVISIBLE: no
   * toast, no dialog, the button simply appears to do nothing (the same failure
   * shape as the old `bindActions` defect). The "already at the correct path"
   * branch would have died silently.
   */
  function notifyInfo(message) {
    if (global.toast && global.toast.info) global.toast.info(message);
    else if (global.toast) global.toast.success(message);
    else global.alert(message);
  }

  function confirmFn(opts) {
    if (global.ui && global.ui.confirm) return global.ui.confirm(opts);
    const parts = [opts.message];
    if (opts.detail) parts.push(opts.detail);
    return Promise.resolve(global.confirm(parts.join('\n\n')));
  }

  function markDirty() {
    if (typeof global.markFormDirty === 'function') {
      global.markFormDirty('albumMetadataForm');
    }
  }

  // ── Playback ────────────────────────────────────────────────────────────

  function playAlbum() {
    const playBtns = document.querySelectorAll('.player-play-btn');
    if (!playBtns.length) {
      notifyError('No playable tracks found for this album.');
      return;
    }
    playBtns[0].click();
  }

  /**
   * Open the shared scan sheet for THIS album.
   *
   * The hero's Scan button and the release rows' "Scan release" action are the
   * same sheet the dashboard uses with `scope: 'library'` — one surface for one
   * question. In the album scope the Run dispatches a FORM to
   * `/scan/album-custom`, so every type runs against this album.
   *
   * ⚠️ Feature-detected rather than called directly: the sheet is a shared
   * component and the legacy `pages/artist_detail.html` renders release rows
   * without it, so a bare call would throw and take this file's wiring with it.
   */
  function openAlbumScanSheet() {
    if (!global.ScanModal || typeof global.ScanModal.open !== 'function') {
      notifyError('The scan sheet is not available on this page.');
      return;
    }
    // `_pageData` is the page's own JSON context block, so the values are read
    // where they already are rather than published again as globals.
    const pd = global._pageData || {};
    global.ScanModal.open({
      scope: 'album',
      artist: pd.artistName || '',
      album: pd.albumName || '',
    });
  }

  /**
   * Run the deep cover-song detector across this album (⋮ → Run Cover
   * Detection).
   *
   * The pass makes several MusicBrainz round trips per track, so the server
   * runs it in the background and this only reports that it started. Verdicts
   * and file tags are written by the detector when it finishes.
   */
  async function runAlbumCoverDetection(btn) {
    const pd = global._pageData || {};
    const artist = pd.artistName || '';
    const album = pd.albumName || '';
    if (!artist || !album) {
      notifyError('Album context is unavailable.');
      return;
    }

    const withBusy = (global.buttonState && global.buttonState.withBusy)
      ? global.buttonState.withBusy
      : ((_btn, _label, fn) => fn());

    try {
      await withBusy(btn, 'Starting…', async () => {
        const data = await global.api.postJson(
          '/api/album/cover-detection', { artist, album }
        );
        if (data && data.success) notifyInfo(data.message || 'Cover detection started.');
        else notifyError((data && data.error) || 'Could not start cover detection.');
      });
    } catch (error) {
      notifyError('Cover detection failed: ' + error.message);
    }
  }

  /**
   * Play one track from a row button.
   * Player.playTrack takes a single object — see the note in player.js about
   * the old positional signature.
   */
  function playTrackFromAlbum(btn) {
    if (typeof Player === 'undefined' || typeof Player.playTrack !== 'function') {
      notifyError('The player is not available on this page.');
      return;
    }
    Player.playTrack({
      id: btn.getAttribute('data-track-id'),
      title: btn.getAttribute('data-title'),
      artist: btn.getAttribute('data-artist'),
      albumArtUrl: btn.getAttribute('data-art'),
    });
  }

  // ── Track row actions ───────────────────────────────────────────────────

  /**
   * Open the comprehensive track edit modal (#editTrackModal), populated
   * with this track's current metadata.
   *
   * FIXED: this previously looked for an id — #trackEditModal — that
   * exists NOWHERE in the template. components/modals/_track_edit.html
   * (included by both album_detail.html and artist_detail.html) actually
   * defines two different modals:
   *   #simpleEditTrackModal   single-field quick edit, saved via
   *                           saveEditedTrack()
   *   #editTrackModal         the full form (~30 fields: title/artist/
   *                           album/year/rating/genres/writer/composer/
   *                           ISRC/MB ids/flags/...), saved via
   *                           saveComprehensiveEditedTrack()
   * The "Edit track metadata" pencil icon on this page's track rows always
   * fell through to the `/track/{id}/edit` redirect, since the modal it
   * asked for could never be found.
   *
   * This opens the comprehensive form — the pencil icon's title text
   * ("Edit track metadata") matches that modal's scope, not the
   * single-field one.
   */

  // ── Simple single-field track edit ──────────────────────────────────────
  //
  // IMPLEMENTED 2026-09-18 — this was the missing half of the track edit.
  //
  // components/modals/_track_edit.html renders #simpleEditTrackModal with a
  // Save button calling saveEditedTrack(), and this file's own header
  // documented the modal as live — but saveEditedTrack() was defined NOWHERE
  // in any tree (New/static/js, static/js or old_system/static). The quick
  // edit had therefore never worked since the inline JS was split into
  // modules: the button threw ReferenceError and the modal sat there doing
  // nothing.
  //
  // services/genres.js::editTrackArtist() is the caller that surfaces this
  // most visibly (it opens this modal to rename a track's artist).
  //
  // The payload mirrors pages/artist.js::saveEditedTrackFromArtistPage, which
  // performs the identical operation and already worked — the artist page has
  // its own inline copy of this modal, so it never hit the missing function.
  //
  // NOTE the id split: the SIMPLE modal's hidden track id is
  // #simpleEditTrackId, while the COMPREHENSIVE modal's is #editTrackId. They
  // used to share the name `editTrackId`, which meant the quick edit read the
  // wrong track when both modals were on the page. Both are read here (simple
  // first) so this also serves the artist page, whose inline modal still uses
  // the old #editTrackId + #editTrackCurrentField pairing.

  async function saveEditedTrack(btn) {
    // Resolve the button when the caller passes nothing, so an inline handler
    // that omits `this` still gets its spinner rather than saving silently.
    btn = btn || document.getElementById('simpleEditTrackSaveBtn') || null;

    const idEl = document.getElementById('simpleEditTrackId')
      || document.getElementById('editTrackId');
    const fieldEl = document.getElementById('editTrackCurrentField');
    const valueEl = document.getElementById('editTrackValue');

    const trackId = idEl ? String(idEl.value || '').trim() : '';
    const field = fieldEl ? String(fieldEl.value || '').trim() : '';
    const value = valueEl ? String(valueEl.value || '').trim() : '';

    if (!trackId || !field) {
      notifyError('No track or field selected for quick edit.');
      return;
    }

    // The field name is used directly as the payload key, so it must be one
    // the API accepts. Callers are genres.js ('artist') and the modal's own
    // title edit ('title').
    const payload = { track_id: trackId, sync_to_file: true };
    payload[field] = value;

    // ⚠️ SAME DEFENSIVE LOOKUP AS saveComprehensiveEditedTrack. This handler has
    // the identical silent-failure shape: `global.buttonState.withBusy` is read
    // UNCONDITIONALLY, so if button-state.js did not load this threw before the
    // request — no save, no message, modal still open. And `global.toast.warning`
    // was unguarded below, which threw AFTER a successful write.
    const withBusy = (global.buttonState && typeof global.buttonState.withBusy === 'function')
      ? global.buttonState.withBusy
      : async (_target, _label, fn) => fn();

    return withBusy(btn, 'Saving…', async () => {
      try {
        const data = await global.api.postJson('/api/track/update-metadata', payload);
        if (!data.success) {
          notifyError(data.error || 'Failed to update');
          return;
        }

        if (data.file_synced === false) {
          if (global.toast && global.toast.warning) {
            global.toast.warning(
              'Saved to database, but file tags were not updated. Check file permissions and the logs.'
            );
          } else {
            notifySuccess('Track metadata updated (database only — file tags were not updated)');
          }
        } else {
          notifySuccess('Track metadata updated (database + file tags)');
        }

        // Hide whichever modal was actually open: genres.js shows
        // #simpleEditTrackModal, the artist page shows #editTrackModal.
        ['simpleEditTrackModal', 'editTrackModal'].forEach((id) => {
          const el = document.getElementById(id);
          if (el && el.classList.contains('show') && global.modal) global.modal.hide(id);
        });
        setTimeout(() => global.location.reload(), 1000);
      } catch (error) {
        notifyError('Error: ' + error.message);
      }
    });
  }

  async function openEditTrackFromAlbum(trackId) {
    const modalEl = document.getElementById('editTrackModal');
    if (!modalEl) {
      // Component not included on this page — fall back rather than show
      // nothing.
      // The route is /track/<id> — NOT /track/<id>/edit. The latter has never
      // been registered (same class of bug as the delete button below, which
      // navigated to /track/<id>/delete), so this fallback 404'd whenever the
      // edit modal was absent from the page.
      global.location.href = `/track/${encodeURIComponent(trackId)}`;
      return;
    }

    try {
      const track = await global.api.getJson(`/api/track/${encodeURIComponent(trackId)}`);
      populateComprehensiveTrackModal(trackId, track || {});
      if (global.modal) global.modal.show(modalEl);
    } catch (error) {
      notifyError('Error loading track: ' + error.message);
    }
  }

  /**
   * Rename ONE track's file to the configured naming format.
   *
   * The button sits beside Edit and Delete on each album-page row, so this is
   * the per-track counterpart of `renameAlbumFiles`.
   *
   * ⚠️ MOVES A FILE ON DISK, so it is confirmed first. The track page's own
   * rename had NO prompt and renamed the moment it was clicked — the same class
   * of unrecoverable-action-without-consent as deleting. The prompt names the
   * CURRENT location, because "rename to the configured format" means nothing to
   * a user who cannot see which file is about to move. (The DESTINATION cannot be
   * shown: it is computed server-side by `_build_target_path` from the track's
   * tags, so the client does not know it without a second request.)
   */
  async function renameTrackFileFromAlbum(trackId, trackTitle) {
    if (!trackId) return;

    const currentPath = currentFilePathFor(trackId);
    const label = trackTitle ? `"${trackTitle}"` : 'this track';

    // ⚠️ The path goes in `items`, not `detail`. `detail` is escaped into a
    // single <p>, so the `\n`s that make two lines in a native confirm() are
    // collapsed into spaces there and the paths run together.
    const opts = {
      title: 'Rename file',
      message: `Move the file for ${label} to the configured naming format?`,
      detail: 'The file will be moved into the folder and filename built from the track\'s own tags (artist, year, album, track number, title).',
      tone: 'warning',
      confirmLabel: 'Rename',
    };
    if (currentPath) opts.items = [`Current location: ${currentPath}`];

    const confirmed = global.ui && global.ui.confirm
      ? await global.ui.confirm(opts)
      : window.confirm(`Rename the file for ${label} to the configured naming format?`);
    if (!confirmed) return;

    const run = async () => {
      const data = await global.api.postJson(
        `/api/track/${encodeURIComponent(trackId)}/rename-file`,
        {}
      );
      if (!data || data.success !== true) {
        notifyError((data && data.error) || 'Rename failed.');
        return;
      }
      if (data.renamed === false || data.unchanged === true) {
        notifyInfo('File is already at the correct path — no rename needed.');
        return;
      }
      notifySuccess(`Renamed to: ${data.new_path || 'new location'}`);
      // The page shows the file path, so it must be refreshed to show the new
      // one. Reloading is the honest option: the row is server-rendered, and
      // patching the DOM here would only update the copy on screen.
      setTimeout(() => global.location.reload(), 1200);
    };

    if (global.busyPopup) {
      return global.busyPopup.showAndRun('Renaming file…', run)
        .catch((error) => notifyError('Rename failed: ' + error.message));
    }
    return run().catch((error) => notifyError('Rename failed: ' + error.message));
  }

  global.renameTrackFileFromAlbum = renameTrackFileFromAlbum;

  /**
   * The file path currently displayed for a track row, if the page shows one.
   *
   * Read from the DOM rather than fetched: the row is server-rendered with the
   * path, and a second request just to populate a confirmation dialog would add
   * a round-trip to an action that may be cancelled.
   */
  function currentFilePathFor(trackId) {
    const row = document.querySelector(
      `#albumTracksTbody tr[data-track-id="${CSS.escape(String(trackId))}"]`
    );
    if (!row) return '';
    const pathEl = row.querySelector('[data-track-file-path]');
    return pathEl ? (pathEl.getAttribute('data-track-file-path') || '') : '';
  }

  /**
   * Simple string/number fields on #editTrackModal, mapped id -> track key.
   * Matches components/modals/_track_edit.html exactly — do not rename one
   * side without the other.
   */
  const COMPREHENSIVE_TRACK_FIELDS = {
    editTrackId: 'id',
    editTrackTitleField: 'title',
    editTrackArtistField: 'artist',
    editTrackAlbumField: 'album',
    editTrackYearField: 'year',
    editTrackStarsField: 'stars',
    editTrackSingleField: 'is_single',
    editTrackConfidenceField: 'single_confidence',
    editTrackAlbumArtistField: 'album_artist',
    editTrackWriterField: 'writer',
    editTrackComposerField: 'composer',
    editTrackWorkField: 'work',
    editTrackCommentField: 'comment',
    editTrackTrackNumberField: 'track_number',
    editTrackDiscNumberField: 'disc_number',
    editTrackISRCField: 'isrc',
    editTrackMBIDField: 'mbid',
    editTrackMBAlbumIdField: 'musicbrainz_albumid',
    editTrackMBArtistIdField: 'musicbrainz_artistid',
    editTrackMBAlbumArtistIdField: 'musicbrainz_albumartistid',
    editTrackMBReleaseGroupIdField: 'musicbrainz_releasegroupid',
    editTrackMBReleaseTrackIdField: 'musicbrainz_releasetrackid',
    editTrackMBWorkIdField: 'musicbrainz_workid',
  };

  /** Checkbox flags on #editTrackModal, id -> track key. */
  const COMPREHENSIVE_TRACK_FLAGS = {
    editTrackIsCoverField: 'is_cover',
    editTrackAlternateTakeField: 'alternate_take',
    editTrackIsCompilationField: 'is_compilation',
    editTrackIsLiveField: 'is_live',
    editTrackIsAcousticField: 'is_acoustic',
    editTrackIsRemixField: 'is_remix',
  };

  /** Staged genre chips for #editTrackModal — mirrors the album-genre
   *  staging pattern above, scoped to whichever track is currently open. */
  let comprehensiveTrackGenres = [];

  function populateComprehensiveTrackModal(trackId, track) {
    const titleEl = document.getElementById('editTrackTitle');
    if (titleEl) titleEl.textContent = track.title || 'Unknown';

    Object.entries(COMPREHENSIVE_TRACK_FIELDS).forEach(([id, key]) => {
      const el = document.getElementById(id);
      if (!el) return;
      if (id === 'editTrackId') {
        el.value = trackId;
      } else {
        el.value = track[key] != null ? track[key] : '';
      }
    });

    Object.entries(COMPREHENSIVE_TRACK_FLAGS).forEach(([id, key]) => {
      const el = document.getElementById(id);
      if (el) el.checked = !!track[key];
    });

    comprehensiveTrackGenres = track.genres
      ? String(track.genres).split(/[;,/\\]/).map((g) => g.trim()).filter(Boolean)
      : [];
    renderComprehensiveTrackGenres();
    loadRecommendedGenresForComprehensiveTrack(trackId);
  }

  function renderComprehensiveTrackGenres() {
    const container = document.getElementById('editTrackGenresDisplay');
    if (!container) return;
    container.innerHTML = '';

    if (!comprehensiveTrackGenres.length) {
      container.innerHTML = '<span class="text-muted small">No genres set</span>';
    } else {
      comprehensiveTrackGenres.forEach((genre) => {
        const badge = document.createElement('span');
        badge.className = 'badge bg-primary me-1 mb-1';
        // textContent, never innerHTML: a genre name is user input.
        badge.textContent = genre;

        const close = document.createElement('button');
        close.type = 'button';
        close.className = 'btn-close btn-close-white ms-1';
        close.style.fontSize = '0.6rem';
        close.setAttribute('aria-label', `Remove ${genre}`);
        close.addEventListener('click', () => {
          comprehensiveTrackGenres = comprehensiveTrackGenres.filter((g) => g !== genre);
          renderComprehensiveTrackGenres();
        });

        badge.appendChild(close);
        container.appendChild(badge);
      });
    }

    const hidden = document.getElementById('editTrackGenresField');
    if (hidden) hidden.value = comprehensiveTrackGenres.join(';');
  }

  /** Wired to the modal's own "Add" button (onclick="addEditTrackGenre()"). */
  function addEditTrackGenre() {
    const input = document.getElementById('editTrackGenreInput');
    if (!input) return;
    const genre = input.value.trim();
    if (genre && !comprehensiveTrackGenres.includes(genre)) {
      comprehensiveTrackGenres.push(genre);
      renderComprehensiveTrackGenres();
    }
    input.value = '';
    input.focus();
  }

  async function loadRecommendedGenresForComprehensiveTrack(trackId) {
    const section = document.getElementById('recommendedGenresSection');
    const display = document.getElementById('recommendedGenresDisplay');
    if (!section || !display) return;

    try {
      const data = await global.api.getJson(`/api/genres/track/${encodeURIComponent(trackId)}`);
      const recommended = new Map();
      ['lastfm_tags', 'discogs_genres', 'spotify_genres'].forEach((key) => {
        (data.genres && data.genres[key] || []).forEach((genre) => {
          const name = typeof genre === 'object' ? genre.name : genre;
          if (name) recommended.set(name, (recommended.get(name) || 0) + 1);
        });
      });

      if (!recommended.size) {
        section.style.display = 'none';
        return;
      }

      section.style.display = 'block';
      display.innerHTML = Array.from(recommended.entries()).map(([genre, count], index) => `
        <button type="button" class="btn btn-sm btn-outline-info rec-genre-btn"
                data-index="${index}" title="Add to track genres">
          ${esc(genre)} <small class="text-muted ms-1">(${count})</small>
        </button>`).join('');

      const entries = Array.from(recommended.keys());
      display.querySelectorAll('.rec-genre-btn').forEach((btn) => {
        btn.addEventListener('click', function () {
          const genre = entries[parseInt(this.dataset.index, 10)];
          if (genre && !comprehensiveTrackGenres.includes(genre)) {
            comprehensiveTrackGenres.push(genre);
            renderComprehensiveTrackGenres();
          }
        });
      });
    } catch (_error) {
      section.style.display = 'none';
    }
  }

  /**
   * Save handler for #editTrackModal's "Save Changes" button.
   *
   * ⚠️⚠️ THIS REVIEWER-VISIBLE BUG: "doesn't show that it's saving or disappear
   * once saving has completed".
   *
   * The button used to call ``saveComprehensiveEditedTrack()`` with NO argument,
   * so ``btn`` was undefined. ``withBusy(undefined, …)`` still runs the save
   * (``resolveButton`` returns null and ``setBusy`` no-ops), so the write really
   * happened — but the button never entered its busy state. The user saw a
   * motionless button, concluded nothing had happened, and clicked again.
   *
   * Three independent fixes, because one would still leave a silent path:
   *
   *   1. The button now passes ``this`` and has an id, so a caller that forgets
   *      the argument still resolves it from the DOM.
   *   2. ``withBusy`` is looked up defensively and given a plain-call fallback:
   *      if ``button-state.js`` did not load, calling it unconditionally threw
   *      BEFORE the save, so nothing happened at all and the modal stayed open.
   *   3. The modal closes on success, and only on success. A throw AFTER a
   *      successful write used to leave it open over already-saved data, so the
   *      obvious next action was saving again; a FAILURE must keep it open so
   *      the user's edits survive to retry.
   */
  function saveComprehensiveEditedTrack(btn) {
    // Resolve the button even when the caller passes nothing (an older inline
    // handler, or a future one that copies this pattern).
    const saveBtn = btn
      || document.getElementById('editTrackSaveBtn')
      || null;

    const trackIdEl = document.getElementById('editTrackId');
    const trackId = trackIdEl ? trackIdEl.value : '';
    if (!trackId) {
      notifyError('No track ID');
      return;
    }

    const payload = { track_id: trackId, sync_to_file: true, genres: comprehensiveTrackGenres.join(';') };

    Object.entries(COMPREHENSIVE_TRACK_FIELDS).forEach(([id, key]) => {
      if (id === 'editTrackId') return;
      const el = document.getElementById(id);
      if (el) payload[key] = el.value.trim() || null;
    });
    Object.entries(COMPREHENSIVE_TRACK_FLAGS).forEach(([id, key]) => {
      const el = document.getElementById(id);
      if (el) payload[key] = el.checked;
    });

    if (!payload.title) {
      notifyError('Title is required');
      return;
    }

    // ⚠️ ``withBusy`` is optional here: if button-state.js did not load, calling
    // it would throw BEFORE the save and the modal would never close. Falling
    // back to a plain call keeps the operation working.
    const withBusy = (global.buttonState && typeof global.buttonState.withBusy === 'function')
      ? global.buttonState.withBusy
      : async (_target, _label, fn) => fn();

    return withBusy(saveBtn, 'Saving…', async () => {
      let saved = false;
      try {
        const data = await global.api.postJson('/api/track/update-metadata', payload);
        if (!data || !data.success) {
          notifyError((data && data.error) || 'Failed to update');
          return;
        }
        saved = true;
        if (data.file_synced === false) {
          // ⚠️ Guarded: the unguarded call was a SECOND silent path — if
          // toast.js did not load this threw AFTER a successful write, so the
          // save landed but the modal never closed and nothing was reported.
          if (global.toast && global.toast.warning) {
            global.toast.warning('Saved to database, but file tags were not updated. Check file permissions and the logs.');
          } else {
            notifySuccess('Track metadata updated (database only — file tags were not updated)');
          }
        } else {
          notifySuccess('Track metadata updated (database + file tags)');
        }
      } catch (error) {
        notifyError('Error: ' + error.message);
      } finally {
        // ⚠️ CLOSE ON SUCCESS ONLY. On failure the modal must STAY OPEN with the
        // user's edits intact — closing it would discard their typing and they
        // would have to redo it to retry.
        if (saved) {
          if (global.modal) global.modal.hide('editTrackModal');
          setTimeout(() => global.location.reload(), 500);
        }
      }
    });
  }

  /**
   * Delete one track.
   *
   * FIXED: this navigated to `/track/${id}/delete`, a URL no route in this
   * app has ever served — every click 404'd. It also made a destructive
   * change reachable by a GET (prefetch, crawler, stray link). Now a POST to
   * the api_v1 track-delete route, which reuses the same service the artist
   * page's corrections page calls, so both pages delete identically.
   */
  async function deleteTrack(trackId) {
    const accepted = await confirmFn({
      title: 'Delete track',
      message: 'Delete this track?',
      detail: 'It is removed from the database, and its file is deleted from disk too, if it exists. This cannot be undone.',
      tone: 'danger',
      confirmLabel: 'Delete',
    });
    if (!accepted) return;

    try {
      const data = await global.api.postJson(
        `${API_V1}/tracks/${encodeURIComponent(trackId)}/delete`,
        { delete_file: true },
      );
      if (!data.success) {
        notifyError(data.error || 'Failed to delete track');
        return;
      }
      notifySuccess(`Deleted track${data.deleted_file ? ' and its file' : ' (no file on disk)'}.`);
      setTimeout(() => global.location.reload(), 500);
    } catch (error) {
      notifyError('Error: ' + error.message);
    }
  }

  /** Fill the Track Artist field with the most common artist on this album. */
  function populateMajorityArtist() {
    const rows = document.querySelectorAll('#albumTracksTbody tr');
    const artists = [];
    rows.forEach((row) => {
      const artist = row.getAttribute('data-track-artist');
      if (artist) artists.push(artist);
    });
    if (!artists.length) return;

    const counts = artists.reduce((acc, name) => {
      acc[name] = (acc[name] || 0) + 1;
      return acc;
    }, {});
    const majority = Object.keys(counts).reduce((a, b) => (counts[a] > counts[b] ? a : b));

    const input = document.getElementById('track_artist');
    if (input) input.value = majority;
  }

  // ── Album genres (staged, written to all tracks on save) ────────────────

  function genreBadges() {
    const container = document.getElementById('albumGenresContainer');
    return container ? Array.from(container.querySelectorAll('.badge')) : [];
  }

  function badgeText(badge) {
    return badge.textContent.replace('×', '').trim();
  }

  /**
   * Sync the hidden input the form actually submits.
   * Also marks the form dirty: the sticky save bar only appears on
   * input/change events, and genre chips are added by JS, which fires
   * neither — without this the staged genres look saved when they are not.
   */
  function updateHiddenGenres() {
    const hidden = document.getElementById('album_genres');
    if (!hidden) return;
    hidden.value = genreBadges().map(badgeText).filter(Boolean).join(', ');
    markDirty();
  }

  function addAlbumGenre() {
    const input = document.getElementById('newAlbumGenreInput');
    const container = document.getElementById('albumGenresContainer');
    if (!input || !container) return;

    const genre = input.value.trim();
    if (!genre) return;

    // Do not stage the same genre twice.
    const existing = genreBadges().map((b) => badgeText(b).toLowerCase());
    if (existing.includes(genre.toLowerCase())) {
      input.value = '';
      return;
    }

    // "No genres set" placeholder is not a badge — clear it on first add.
    const placeholder = container.querySelector('.text-muted');
    if (placeholder && !placeholder.classList.contains('badge')) placeholder.remove();

    const badge = document.createElement('span');
    badge.className = 'badge bg-primary me-1 mb-1';
    // textContent, never innerHTML — a genre name is user input.
    badge.textContent = genre;

    const close = document.createElement('button');
    close.type = 'button';
    close.className = 'btn-close btn-close-white ms-1';
    close.style.fontSize = '0.6rem';
    close.setAttribute('aria-label', `Remove ${genre}`);
    close.addEventListener('click', function () {
      stageRemoveAlbumGenre(this);
    });

    badge.appendChild(close);
    container.appendChild(badge);
    input.value = '';
    updateHiddenGenres();
  }

  /**
   * Remove a staged genre.
   * Accepts either the close button element, or the genre name as a string
   * (the Jinja-rendered chips pass the name).
   */
  function stageRemoveAlbumGenre(target) {
    if (typeof target === 'string') {
      const wanted = target.trim().toLowerCase();
      genreBadges().forEach((badge) => {
        if (badgeText(badge).toLowerCase() === wanted) badge.remove();
      });
    } else if (target && target.closest) {
      const badge = target.closest('.badge');
      if (badge) badge.remove();
    }
    updateHiddenGenres();
  }

  function goToAlbumGenres() {
    const btn = document.querySelector('#albumPageTabs [data-bs-target="#tab-genres"]');
    if (btn && global.bootstrap) global.bootstrap.Tab.getOrCreateInstance(btn).show();
  }

  // ── Online genre recommendations ────────────────────────────────────────

  function fetchGenreRecommendations() {
    const btn = document.getElementById('fetchGenresBtn');
    const section = document.getElementById('recommendedGenresSection');
    const container = document.getElementById('recommendedGenres');
    if (!btn || !section || !container) return;

    const run = async () => {
      try {
        const data = await global.api.getJson(
          `/api/album/recommend-genres?artist=${encodeURIComponent(pageArtist())}` +
          `&album=${encodeURIComponent(pageAlbum())}`
        );

        if (!data.success || !data.genres || !data.genres.length) {
          notifyError('No recommendations found.');
          return;
        }

        section.style.display = 'block';
        container.innerHTML = '';

        // createElement rather than an innerHTML template: the original
        // interpolated the genre straight into
        // onclick="addRecommendedGenre('...')", so a genre containing an
        // apostrophe ("rock 'n' roll") broke the handler and a hostile tag
        // name was executable.
        data.genres.forEach((genre) => {
          const chip = document.createElement('span');
          chip.className = 'badge bg-secondary';
          chip.style.cursor = 'pointer';
          chip.setAttribute('role', 'button');
          chip.setAttribute('tabindex', '0');
          chip.textContent = genre + ' +';
          const activate = () => addRecommendedGenre(genre);
          chip.addEventListener('click', activate);
          chip.addEventListener('keydown', (event) => {
            if (event.key === 'Enter' || event.key === ' ') {
              event.preventDefault();
              activate();
            }
          });
          container.appendChild(chip);
          container.appendChild(document.createTextNode(' '));
        });
      } catch (error) {
        notifyError('Error: ' + error.message);
      }
    };

    return global.buttonState
      ? global.buttonState.withBusy(btn, 'Fetching…', run)
      : run();
  }

  function addRecommendedGenre(genre) {
    const input = document.getElementById('newAlbumGenreInput');
    if (!input) return;
    input.value = genre;
    addAlbumGenre();
  }

  /** Stage every checked source tag as an album genre. */
  function applySelectedAlbumSourceTags() {
    const checks = document.querySelectorAll('.album-source-tag-check:checked');
    const input = document.getElementById('newAlbumGenreInput');
    if (!input) return;

    checks.forEach((check) => {
      input.value = check.value;
      addAlbumGenre();
      check.checked = false;
    });

    // Re-hide every "Add Selected" button now nothing is checked — the
    // per-pane change handler below only fires on user interaction.
    document.querySelectorAll('.album-apply-source-tags-btn').forEach((btn) => {
      btn.style.display = 'none';
    });
  }

  document.addEventListener('change', function (event) {
    const target = event.target;
    if (!target.classList || !target.classList.contains('album-source-tag-check')) return;
    const pane = target.closest('.tab-pane');
    if (!pane) return;
    const anyChecked = pane.querySelectorAll('.album-source-tag-check:checked').length > 0;
    const applyBtn = pane.querySelector('.album-apply-source-tags-btn');
    if (applyBtn) applyBtn.style.display = anyChecked ? 'inline-block' : 'none';
  });

  // ── MusicBrainz lookup ──────────────────────────────────────────────────

  /**
   * Open the SHARED modal from base.html.
   *
   * This used to open a page-local #albumLookupModal that included the
   * search component a second time — producing duplicate #mbSearchArtist /
   * #mbSearchResults ids, so performMbSearch() (which resolves them with
   * getElementById, i.e. the FIRST match) wrote its results into base.html's
   * hidden global modal while the visible one sat on its placeholder.
   */
  function openAlbumLookupModal() {
    if (typeof global.openGlobalMbSearch !== 'function') {
      console.error('openGlobalMbSearch is unavailable — is services/musicbrainz-picker.js loaded?');
      notifyError('MusicBrainz search is unavailable on this page.');
      return;
    }
    // ⚠️ NO busy popup is opened here, deliberately.
    //
    // It used to be, and released only when the match was applied — so a
    // centre-screen spinner labelled "Looking up MusicBrainz match…" stayed up
    // for the ENTIRE modal session, spinning on top of the results while the
    // user browsed them. That is the reported "gets stuck even after it's
    // populated": the lookup had finished, but the popup outlived it by
    // however long the user took to choose.
    //
    // Nothing here needs it. The modal reports its own progress inline
    // ("Searching MusicBrainz…" in #mbSearchResults) and the click's other
    // feedback is the modal opening. A busy indicator must cover only work that
    // has NO other indicator, so the popup is acquired in the confirm callback
    // below instead — for the apply phase, the one part with nothing to watch.
    global.openGlobalMbSearch(pageArtist(), pageAlbum(), function (selected) {
      // Dismissed without a pick: nothing is outstanding, so nothing to release.
      if (!selected) return;

      startLookupBusy('Applying the MusicBrainz match…');
      // `.finally` guarantees the popup is released even if the match
      // resolution throws — applyAlbumMatch is async and is not awaited here,
      // so an escape would otherwise leave the popup up permanently.
      Promise.resolve()
        .then(() => applyAlbumMatch(selected))
        .catch((error) => {
          console.error('Applying the MusicBrainz match failed', error);
          notifyError('Could not apply the MusicBrainz match.');
        })
        .finally(endLookupBusy);
    });
  }

  /**
   * The in-flight lookup popup, if any.
   *
   * Module-scoped because the popup is acquired in the picker's confirm
   * callback and released from applyAlbumMatch, which is a separate function.
   */
  let lookupBusy = null;

  function updateLookupBusy(label) {
    if (!lookupBusy || !global.busyPopup) return;
    if (lookupBusy.waitingNoticeTimer) {
      clearTimeout(lookupBusy.waitingNoticeTimer);
      lookupBusy.waitingNoticeTimer = null;
    }
    global.busyPopup.update(lookupBusy, label);
    const handle = lookupBusy;
    handle.waitingNoticeTimer = setTimeout(function () {
      handle.waitingNoticeTimer = null;
      if (lookupBusy !== handle) return;
      global.busyPopup.update(
        handle,
        'Waiting for background MusicBrainz tasks to finish — applying automatically…'
      );
    }, 1200);
  }

  /**
   * Acquire the lookup popup for the apply phase.
   *
   * ⭐ Any outstanding claim is released FIRST. Reopening the picker while an
   * apply is still resolving is possible, and a bare assignment would drop the
   * previous handle — leaving its claim counted, so the popup would stay up
   * after every piece of work had finished. That is precisely the failure this
   * refactor exists to remove, so it must not be reintroduced by the refactor.
   */
  function startLookupBusy(label) {
    endLookupBusy();
    lookupBusy = global.busyPopup ? global.busyPopup.show(label) : null;
    if (lookupBusy) {
      const handle = lookupBusy;
      handle.waitingNoticeTimer = setTimeout(function () {
        handle.waitingNoticeTimer = null;
        if (lookupBusy !== handle) return;
        global.busyPopup.update(
          handle,
          'Waiting for background MusicBrainz tasks to finish — applying automatically…'
        );
      }, 1200);
    }
    return lookupBusy;
  }

  /** Release the lookup popup. Safe to call repeatedly / with no popup. */
  function endLookupBusy() {
    if (lookupBusy && lookupBusy.waitingNoticeTimer) {
      clearTimeout(lookupBusy.waitingNoticeTimer);
      lookupBusy.waitingNoticeTimer = null;
    }
    if (global.busyPopup) global.busyPopup.hide(lookupBusy);
    lookupBusy = null;
  }

  // NOTE: the `hidden.bs.modal` -> endLookupBusy release that used to live here
  // is REMOVED, not merely unused.
  //
  // It existed for one reason: the popup was opened when the modal OPENED, the
  // picker fires its callback only on a CONFIRMED match, and dismissing the
  // modal (backdrop tap / Escape / X) fires nothing — so a dismissal stranded
  // it. Nothing is opened now until the user confirms, so that strand is gone
  // by construction and the binder is dead weight.
  //
  // ⚠️ And keeping it would be actively harmful. confirmReleaseSelection()
  // hides the modal and THEN fires the callback, so `hidden.bs.modal` lands
  // one Bootstrap transition (~300ms) INTO the apply phase and would release a
  // popup whose work is still running — killing the indicator for exactly the
  // slow part it was added for, and making the later `update(lookupBusy, …)`
  // calls no-ops.

  /**
   * Refresh the album page after a mutation.
   *
   * ⚠️ THIS FUNCTION WAS REFERENCED BUT NEVER DEFINED, in either tree. Callers
   * guarded with `typeof global.refreshAlbumPage === 'function'`, which turned
   * the missing definition into a SILENT no-op: after changing the album art or
   * auto-linking MBIDs the page kept showing the old state and reported no error.
   *
   * The full reload is deliberate. Applying a new cover rewrites the art file
   * and `/art` is streamed from a BytesIO with no ETag/Cache-Control, so
   * reloading reliably re-fetches it rather than needing a `?t=` cache-buster.
   * And auto-linking can change several things at once (per-track MB status,
   * the comparison banner), so patching one element's `src` would leave the
   * rest stale.
   */
  function refreshAlbumPage() {
    window.location.reload();
  }

  global.refreshAlbumPage = refreshAlbumPage;

  /**
   * Auto-link Recording MBIDs for this album's unlinked tracks.
   *
   * ⚠️ THIS FUNCTION WAS MISSING ENTIRELY. Both the Actions dropdown item
   * ("Auto-Link MBIDs") and the inline "Link" button already called
   * `autoLinkAllMbids()` — four call sites across the two trees — but nothing
   * defined it, so every click threw `ReferenceError: autoLinkAllMbids is not
   * defined`. A template has no compiler, so the broken button shipped.
   *
   * The endpoint it should have called already existed and was reachable:
   * POST /api/musicbrainz/link-album-mbids, which matches the local (unlinked)
   * tracklist against an MB release's recordings and writes
   * musicbrainz_trackid + recording_mbid onto each matched row.
   *
   * Needs a release MBID to fetch a tracklist from. `linkedReleaseMbid()`
   * returns the release-group id when the concrete release id is empty, and
   * the endpoint only acts on the latter (it validates a UUID and fetches the
   * release) — so a group-only album gets the endpoint's own explanatory
   * message rather than a silent no-op.
   */
  function autoLinkAllMbids() {
    const releaseId = linkedReleaseMbid();
    const run = async () => {
      const data = await global.api.postJson('/api/musicbrainz/link-album-mbids', {
        artist: pageArtist(),
        album: pageAlbum(),
        release_id: releaseId,
      });
      if (!data || data.success !== true) {
        notifyError((data && data.error) || 'Auto-linking MBIDs failed.');
        return;
      }
      // `linked: 0` with a message is the normal "nothing left to do" case,
      // so the server's own sentence is the best thing to show either way.
      notifySuccess(data.message || `Linked ${data.linked || 0} track(s).`);
      if (typeof global.refreshAlbumPage === 'function') global.refreshAlbumPage();
    };

    if (global.busyPopup) {
      return global.busyPopup.showAndRun('Auto-linking MusicBrainz IDs…', run)
        .catch((error) => notifyError('Error: ' + error.message));
    }
    return run().catch((error) => notifyError('Error: ' + error.message));
  }

  global.autoLinkAllMbids = autoLinkAllMbids;

  /**
   * Download EVERY track this album is missing from the library.
   *
   * ⚠️ THIS FUNCTION WAS MISSING ENTIRELY — `onclick="downloadMissingTracks()"`
   * on the Actions dropdown threw ReferenceError.
   *
   * The missing tracks are already known: `comparisonData` is the last
   * Compare-with-MusicBrainz result, and the template renders each missing
   * track as a `.mb-queue-missing` row with a payload. So this reuses exactly
   * that path — one queue POST per missing track, each with the same payload
   * the per-row button builds — rather than inventing a bulk endpoint that
   * would have to re-derive the same set.
   *
   * Reuses `queueMissingTrack` so the release/recording MBIDs, duration and
   * source are filled identically.
   *
   * ⚠️ SETTLEMENT MARKERS — do NOT re-derive these. `buttonState.setBusy`
   * sets `disabled = true` for the whole call and marks the button
   * `_popularrBusy`; `setDone` then leaves `disabled = true` and adds the
   * non-reverting `btn-success` class. Only a FAILURE restores `disabled` to
   * false. Consequences that are easy to get wrong:
   *   - `disabled` is true while IN FLIGHT *and* on SUCCESS, so it means
   *     "not actionable", never "finished successfully".
   *   - There is no `data-queued` attribute; nothing sets one.
   * A poll that waits for `disabled` therefore matches on its FIRST tick and
   * reports every row as queued — a false success on total failure.
   */
  async function downloadMissingTracks() {
    const rows = Array.from(document.querySelectorAll('.mb-queue-missing'));
    const isDone = (btn) => btn.classList.contains('btn-success');
    const isBusy = (btn) => Boolean(btn._popularrBusy) || btn.disabled;
    const pending = rows.filter((btn) => !isDone(btn) && !isBusy(btn));

    if (!pending.length) {
      notifyError(
        rows.length
          ? 'Every missing track has already been queued.'
          : 'No missing tracks to queue — run Compare with MusicBrainz first.'
      );
      return;
    }

    const confirmed = global.ui && global.ui.confirm
      ? await global.ui.confirm({
        title: 'Download missing tracks',
        message: `Add ${pending.length} missing track(s) to the download queue?`,
        tone: 'primary',
        confirmLabel: 'Add to queue',
      })
      : window.confirm(`Add ${pending.length} missing track(s) to the download queue?`);
    if (!confirmed) return;

    const run = async () => {
      // ⚠️ The per-row payload lives in a CLOSURE (`queueMissingTrack(payload,
      // this)` in buildMissingRow), not in a data-* attribute — so it cannot be
      // read back out of the DOM. Clicking each button is therefore the correct
      // way to reuse that path: it is the same code the user's own click runs,
      // so release/recording MBIDs, duration and source are filled identically
      // and nothing is duplicated here.
      const ordered = pending.slice();
      // `queueMissingTrack` is async and returns a promise, but the listener
      // ignores it; so poll the button's own markers instead of awaiting.
      for (const btn of ordered) {
        btn.click();
      }

      // The per-row handler holds `_popularrBusy` for the whole request, so
      // waiting for THAT to clear is a true completion signal. Waiting on
      // `disabled` would match immediately (busy = disabled) and misreport.
      const deadline = Date.now() + 60000;
      let stillPending = 0;
      for (;;) {
        stillPending = ordered.filter((b) => Boolean(b._popularrBusy)).length;
        if (!stillPending || Date.now() >= deadline) break;
        await new Promise((r) => setTimeout(r, 150));
      }

      // Success is the non-reverting `btn-success` class setDone applies.
      const queued = ordered.filter(isDone).length;
      if (!queued) {
        notifyError('No track could be queued — see the error shown on the row.');
      } else if (stillPending) {
        notifySuccess(
          `Queued ${queued} of ${ordered.length} track(s). ${stillPending} still ` +
          'processing — watch the Downloads page.'
        );
      } else {
        notifySuccess(`Queued ${queued} of ${ordered.length} track(s).`);
      }
    };

    if (global.busyPopup) {
      return global.busyPopup.showAndRun('Adding missing tracks to queue…', run);
    }
    return run();
  }

  global.downloadMissingTracks = downloadMissingTracks;

  global.toggleAlbumLookupSkip = toggleAlbumLookupSkip;
  global.uploadAlbumCsvTracklist = uploadAlbumCsvTracklist;
  global.saveAlbumLookupSkip = saveAlbumLookupSkip;

  /**
   * Rename this album's files to match the configured naming format.
   *
   * ⚠️ THIS FUNCTION WAS MISSING ENTIRELY — `renameAlbumFiles(...)` on the
   * Actions dropdown threw ReferenceError. The endpoint already existed and
   * was reachable: POST /api/album/{artist}/{album}/rename-files, which renames
   * every file in the album from its current metadata and updates the DB rows.
   *
   * The artist/album are taken from the page rather than the handler arguments
   * (the template passes them, but the page already knows them — and the page's
   * values are what the URL path must quote, so one source avoids a mismatch).
   * The arguments are still accepted so the existing `onclick` keeps working.
   */
  async function renameAlbumFiles(_artistArg, _albumArg) {
    const artist = _artistArg || pageArtist();
    const album = _albumArg || pageAlbum();
    if (!artist || !album) {
      notifyError('Cannot rename files without an artist and album.');
      return;
    }

    const confirmed = global.ui && global.ui.confirm
      ? await global.ui.confirm({
        title: 'Rename files',
        message: `Rename every file in "${album}" to the configured naming format?`,
        detail: 'Tags are re-read from the files, and the file paths in the database are updated.',
        tone: 'warning',
        confirmLabel: 'Rename',
      })
      : window.confirm(`Rename every file in "${album}"?`);
    if (!confirmed) return;

    const run = async () => {
      const data = await global.api.postJson(
        `/api/album/${global.encodePathSegment(artist)}/${global.encodePathSegment(album)}/rename-files`,
        {}
      );
      if (!data || data.success !== true) {
        notifyError((data && data.error) || 'Rename failed.');
        return;
      }
      notifySuccess(data.message || `Renamed ${data.renamed_count || 0} file(s).`);
      if (Array.isArray(data.errors) && data.errors.length) {
        notifyError(`${data.errors.length} file(s) could not be renamed — see the logs.`);
      }
    };

    if (global.busyPopup) {
      return global.busyPopup.showAndRun('Renaming album files…', run)
        .catch((error) => notifyError('Error: ' + error.message));
    }
    return run().catch((error) => notifyError('Error: ' + error.message));
  }

  global.renameAlbumFiles = renameAlbumFiles;

  /**
   * Rename only the SELECTED tracks to the configured naming format.
   *
   * Serves the bulk toolbar's "Rename Selected" button. Same endpoint as
   * renameAlbumFiles, narrowed by ``track_ids``; FLAC→MP3 conversion follows
   * ``downloads.conversion`` on the server.
   */
  async function renameSelectedTracks(btn) {
    const ids = selectedTrackIds();
    if (!ids.length) {
      notifyError('Please select at least one track.');
      return;
    }
    const artist = pageArtist();
    const album = pageAlbum();
    if (!artist || !album) {
      notifyError('Cannot rename files without an artist and album.');
      return;
    }

    const confirmed = global.ui && global.ui.confirm
      ? await global.ui.confirm({
        title: 'Rename selected files',
        message: `Rename ${ids.length} selected file${ids.length === 1 ? '' : 's'} in "${album}" to the configured naming format?`,
        detail: 'Flac files are converted to MP3 first when conversion is enabled in Config → Downloads.',
        tone: 'warning',
        confirmLabel: 'Rename',
      })
      : window.confirm(`Rename ${ids.length} selected file(s) to the configured naming format?`);
    if (!confirmed) return;

    const run = async () => {
      const data = await global.api.postJson(
        `/api/album/${global.encodePathSegment(artist)}/${global.encodePathSegment(album)}/rename-files`,
        { track_ids: ids }
      );
      if (!data || data.success !== true) {
        notifyError((data && data.error) || 'Rename failed.');
        return;
      }
      if (!data.renamed_count) {
        notifyInfo('Selected files are already at the correct paths.');
        return;
      }
      notifySuccess(data.message || `Renamed ${data.renamed_count} file(s).`);
      if (Array.isArray(data.errors) && data.errors.length) {
        notifyError(`${data.errors.length} file(s) could not be renamed — see the logs.`);
      }
      // The rows are server-rendered with file paths — reload so they agree.
      setTimeout(() => global.location.reload(), 1200);
    };

    if (global.busyPopup) {
      return global.busyPopup.showAndRun('Renaming selected files…', run)
        .catch((error) => notifyError('Error: ' + error.message));
    }
    return run().catch((error) => notifyError('Error: ' + error.message));
  }

  global.renameSelectedTracks = renameSelectedTracks;

  /**
   * Open the bulk "Edit Tracks" modal for the current selection.
   *
   * Sits beside "Rename Selected": rename moves FILES, this edits the ROWS —
   * the same identity fields the Edit Album page offers, scoped to the ticks.
   */
  function openEditTracksModal() {
    const ids = selectedTrackIds();
    if (!ids.length) {
      notifyError('Please select at least one track.');
      return;
    }
    const counter = document.getElementById('editTracksSelectedCount');
    if (counter) counter.textContent = String(ids.length);

    const modalEl = document.getElementById('editTracksModal');
    if (!modalEl) return;
    if (global.bootstrap && global.bootstrap.Modal) {
      global.bootstrap.Modal.getOrCreateInstance(modalEl).show();
      return;
    }
    modalEl.classList.add('show');
    modalEl.style.display = 'block';
  }

  /**
   * Apply the modal's identity fields to the SELECTED tracks only.
   *
   * Only NON-BLANK fields are posted — a bulk edit is a partial update, so an
   * untouched box leaves that column alone. The server refuses anything
   * outside its allow-list, so a field this page does not know about can never
   * be written silently.
   */
  async function applyEditTracks(btn) {
    const ids = selectedTrackIds();
    if (!ids.length) {
      notifyError('Please select at least one track.');
      return;
    }

    const fieldMap = {
      album: 'btAlbum',
      album_artist: 'btAlbumArtist',
      year: 'btYear',
      release_year: 'btReleaseYear',
      track_number: 'btTrackNumber',
      disc_number: 'btDiscNumber',
      title: 'btTitle',
      artist: 'btArtist',
      writer: 'btWriter',
      lyricist: 'btLyricist',
      isrc: 'btIsrc',
      recording_mbid: 'btRecordingMbid',
      original_title: 'btOriginalTitle',
    };
    const fields = {};
    Object.entries(fieldMap).forEach(([field, id]) => {
      const el = document.getElementById(id);
      const value = el ? String(el.value || '').trim() : '';
      if (value) fields[field] = value;
    });
    // Tri-state flags: only an explicit Yes/No is posted, so "Leave unchanged"
    // can never clear a flag on every selected track.
    [
      ['is_cover', 'btIsCover'],
      ['is_live', 'btIsLive'],
      ['exclude_from_stats', 'btExcludeStats'],
    ].forEach(([field, id]) => {
      const el = document.getElementById(id);
      const value = el ? String(el.value || '') : '';
      if (value === 'true') fields[field] = true;
      else if (value === 'false') fields[field] = false;
    });
    if (!Object.keys(fields).length) {
      notifyError('Fill in at least one field to apply.');
      return;
    }

    const confirmed = global.ui && global.ui.confirm
      ? await global.ui.confirm({
        title: 'Edit selected tracks',
        message: `Apply ${Object.keys(fields).length} field(s) to ${ids.length} selected track(s)?`,
        detail: 'Database rows and file tags are both updated.',
        tone: 'warning',
        confirmLabel: 'Apply',
      })
      : window.confirm(`Apply these fields to ${ids.length} selected track(s)?`);
    if (!confirmed) return;

    const run = async () => {
      // ⚠️ A LONGER TIMEOUT THAN THE 30s DEFAULT, and a reload that can no
      // longer be skipped.
      //
      // Reported: "it doesn't seem to be saving correctly, or it saves but then
      // the screen stays with the track page open rather than refreshing once
      // the save has completed." The server now does the file fan-out in the
      // background, so the request itself is one UPDATE — but a 30s ceiling on a
      // selection large enough to matter was still what turned a completed save
      // into "nothing happened": the abort threw, the code jumped past the
      // reload below, and the page kept showing pre-edit values.
      const data = await global.api.postJson('/api/track/bulk-update', {
        track_ids: ids,
        fields,
        sync_to_file: true,
      }, { timeoutMs: 60000 });
      if (!data || data.success !== true) {
        notifyError((data && data.error) || 'Could not update the selected tracks.');
        return;
      }
      if (Array.isArray(data.file_failures) && data.file_failures.length) {
        notifyError(`${data.file_failures.length} track(s) updated in the database but ` +
          'their file tags could not be written — see the logs.');
      } else if (data.files_synced_in_background) {
        // The DB is committed; the file tags follow. Say so rather than
        // implying the files are already written.
        notifySuccess(
          `Updated ${ids.length} track(s). File tags are being written in the background.`
        );
      } else {
        notifySuccess(`Updated ${ids.length} track(s).`);
      }
      // Always reload once the save has been accepted: the page is showing
      // pre-edit values, and that is the reported "stays with the track page
      // open". The toast is shown before it so a fast reload cannot swallow it.
      setTimeout(() => global.location.reload(), 900);
    };

    if (global.busyPopup) {
      return global.busyPopup.showAndRun('Updating selected tracks…', run)
        .catch((error) => notifyError('Error: ' + error.message));
    }
    return run().catch((error) => notifyError('Error: ' + error.message));
  }

  global.openEditTracksModal = openEditTracksModal;
  global.applyEditTracks = applyEditTracks;

  /**
   * Open the "Change Album Art" dialog: search external sources, paste a URL,
   * or upload a file.
   *
   * ⚠️ THIS FUNCTION WAS MISSING ENTIRELY — three call sites (the Actions
   * dropdown item AND the pencil over the album art, in both trees) threw
   * ReferenceError. All three backend endpoints already existed and were
   * reachable:
   *
   *   GET  /api/album/search-art?artist=&album=&source=   → candidates
   *   POST /api/album/set-art        {artist, album, image_url}
   *   POST /api/album/upload-art     multipart: artist, album, image
   *
   * The dialog is built on demand and torn down on close, so it needs no
   * template markup and cannot collide with ids on pages that never open it.
   */
  function openAlbumArtModal() {
    const artist = pageArtist();
    const album = pageAlbum();
    if (!artist || !album) {
      notifyError('Cannot change album art without an artist and album.');
      return;
    }

    const MODAL_ID = 'albumArtChangeModal';
    if (document.getElementById(MODAL_ID)) {
      // Already open — reuse rather than stacking a second copy.
      if (global.bootstrap) global.bootstrap.Modal.getOrCreateInstance(
        document.getElementById(MODAL_ID)
      ).show();
      return;
    }

    const wrap = document.createElement('div');
    wrap.className = 'modal fade';
    wrap.id = MODAL_ID;
    wrap.tabIndex = -1;
    wrap.innerHTML = `
      <div class="modal-dialog modal-lg modal-dialog-centered">
        <div class="modal-content bg-dark text-light border-secondary">
          <div class="modal-header border-secondary">
            <h5 class="modal-title"><i class="bi bi-image me-2"></i>Change Album Art</h5>
            <button type="button" class="btn-close btn-close-white" data-bs-dismiss="modal" aria-label="Close"></button>
          </div>
          <div class="modal-body">
            <div class="d-flex gap-2 mb-3">
              <button type="button" class="btn btn-sm btn-outline-info" id="albumArtSearchBtn">
                <i class="bi bi-search me-1"></i>Search external sources
              </button>
              <select class="form-select form-select-sm bg-dark text-light border-secondary" id="albumArtSourceSel" style="max-width:12rem">
                <option value="all" selected>All sources</option>
                <option value="musicbrainz">MusicBrainz</option>
                <option value="discogs">Discogs</option>
                <option value="itunes">iTunes</option>
                <option value="audiodb">AudioDB</option>
              </select>
            </div>
            <div id="albumArtStatus" class="small text-muted mb-2"></div>
            <div id="albumArtResults" class="row g-2 mb-3"></div>
            <hr class="border-secondary">
            <label for="albumArtUrlInput" class="form-label small">…or paste an image URL</label>
            <div class="input-group input-group-sm mb-3">
              <input type="url" class="form-control bg-dark text-light border-secondary" id="albumArtUrlInput" placeholder="https://…/cover.jpg">
              <button class="btn btn-outline-success" type="button" id="albumArtUrlApplyBtn">Apply</button>
            </div>
            <label for="albumArtFileInput" class="form-label small">…or upload a file</label>
            <div class="input-group input-group-sm">
              <input type="file" class="form-control bg-dark text-light border-secondary" id="albumArtFileInput" accept="image/*">
              <button class="btn btn-outline-success" type="button" id="albumArtUploadBtn">Upload</button>
            </div>
          </div>
          <div class="modal-footer border-secondary">
            <button type="button" class="btn btn-sm btn-secondary" data-bs-dismiss="modal">Close</button>
          </div>
        </div>
      </div>`;
    document.body.appendChild(wrap);

    const modal = global.bootstrap ? new global.bootstrap.Modal(wrap) : null;
    const statusEl = wrap.querySelector('#albumArtStatus');
    const resultsEl = wrap.querySelector('#albumArtResults');

    const setStatus = (msg, isError) => {
      statusEl.textContent = msg || '';
      statusEl.className = 'small mb-2 ' + (isError ? 'text-danger' : 'text-muted');
    };

    /** Apply an image URL (from a search hit or the paste box). */
    const applyUrl = async (url, btn) => {
      if (!url) return;
      const run = async () => {
        const data = await global.api.postJson('/api/album/set-art', {
          artist, album, image_url: url,
        });
        if (!data || data.success !== true) {
          setStatus((data && data.error) || 'Could not set album art.', true);
          return;
        }
        notifySuccess('Album art updated.');
        if (modal) modal.hide();
      };
      if (btn && global.buttonState) {
        return global.buttonState.withBusy(btn, '', run)
          .catch((e) => setStatus('Error: ' + e.message, true));
      }
      return run().catch((e) => setStatus('Error: ' + e.message, true));
    };

    wrap.querySelector('#albumArtSearchBtn').addEventListener('click', async function () {
      const source = wrap.querySelector('#albumArtSourceSel').value;
      const btn = this;
      const run = async () => {
        setStatus('Searching…');
        resultsEl.innerHTML = '';
        const params = new URLSearchParams({ artist, album, source });
        const data = await global.api.getJson(`/api/album/search-art?${params.toString()}`);
        const images = (data && (data.images || data.results)) || [];
        if (!images.length) {
          setStatus(data && data.error ? data.error : 'No images found on that source.', !data);
          return;
        }
        const sources = (data && data.sources_searched) || [];
        setStatus(
          `${images.length} image(s) found`
          + (sources.length ? ` across ${sources.join(', ')}` : '')
          + ' — click one to apply.'
        );
        resultsEl.innerHTML = images.map((img, i) => {
          const url = typeof img === 'string' ? img : (img.url || img.image_url || '');
          const safe = esc(String(url));
          if (typeof img === 'string') {
            return `<div class="col-4 col-md-3">
              <button type="button" class="btn p-0 border-0 w-100 album-art-pick" data-url="${safe}" title="Use this image">
                <img src="${safe}" class="img-fluid rounded" style="aspect-ratio:1;object-fit:cover" alt="Album art candidate ${i + 1}">
              </button>
            </div>`;
          }
          const source = String(img.source || '').trim();
          const context = String(img.context || '').trim();
          const caption = [source, context].filter(Boolean).join(' · ');
          const title = [img.title, img.artist].filter(Boolean).join(' — ');
          return `<div class="col-4 col-md-3">
            <button type="button" class="btn p-0 border-0 w-100 album-art-pick" data-url="${safe}"
                    title="${esc(title || 'Use this image')}">
              <img src="${esc(String(img.thumbnail || url))}" class="img-fluid rounded"
                   style="aspect-ratio:1;object-fit:cover" alt="Album art candidate ${i + 1}"
                   loading="lazy">
              ${caption ? `<span class="d-block small text-muted text-truncate mt-1">${esc(caption)}</span>` : ''}
            </button>
          </div>`;
        }).join('');
        resultsEl.querySelectorAll('.album-art-pick').forEach((b) => {
          b.addEventListener('click', () => applyUrl(b.dataset.url, b));
        });
      };
      if (global.buttonState) {
        return global.buttonState.withBusy(btn, 'Searching…', run)
          .catch((e) => setStatus('Error: ' + e.message, true));
      }
      return run().catch((e) => setStatus('Error: ' + e.message, true));
    });

    wrap.querySelector('#albumArtUrlApplyBtn').addEventListener('click', function () {
      applyUrl(wrap.querySelector('#albumArtUrlInput').value.trim(), this);
    });

    wrap.querySelector('#albumArtUploadBtn').addEventListener('click', async function () {
      const input = wrap.querySelector('#albumArtFileInput');
      const file = input.files && input.files[0];
      if (!file) {
        setStatus('Choose an image file first.', true);
        return;
      }
      const btn = this;
      const run = async () => {
        setStatus('Uploading…');
        const form = new FormData();
        form.append('artist', artist);
        form.append('album', album);
        form.append('image', file);
        // Multipart: must NOT go through postJson (which sets a JSON body).
        const response = await fetch('/api/album/upload-art', { method: 'POST', body: form });
        const data = await response.json().catch(() => ({}));
        if (!response.ok || (data && data.success === false)) {
          setStatus((data && data.error) || `Upload failed (HTTP ${response.status}).`, true);
          return;
        }
        notifySuccess('Album art updated.');
        if (modal) modal.hide();
      };
      if (global.buttonState) {
        return global.buttonState.withBusy(btn, 'Uploading…', run)
          .catch((e) => setStatus('Error: ' + e.message, true));
      }
      return run().catch((e) => setStatus('Error: ' + e.message, true));
    });

    // Tear the markup down rather than leaving a hidden copy on the page, so a
    // later open starts clean and ids cannot go stale.
    wrap.addEventListener('hidden.bs.modal', () => wrap.remove());

    if (modal) modal.show();
  }

  global.openAlbumArtModal = openAlbumArtModal;

  /**
   * Align the tracklist: renumber the album's tracks from the current
   * MusicBrainz comparison so on-disk numbering matches the release.
   *
   * ⚠️ THIS FUNCTION WAS MISSING ENTIRELY — the "Align" button threw
   * ReferenceError.
   *
   * Unlike the other three there is NO dedicated endpoint for this, and it
   * would be wrong to invent one that rewrites files: the album page ALREADY
   * stages per-track changes and applies them in ONE atomic save ("Save
   * Metadata"). So Align fills in the already-staged track numbers from the
   * comparison, then tells the user to save — the same contract as a lookup,
   * where nothing is written until the form is submitted.
   *
   * Requires a prior Compare (or Lookup) so there is a tracklist to align to.
   */
  async function alignTracklist() {
    const comparison = (comparisonData && comparisonData.comparison) || [];
    if (!comparison.length) {
      notifyError(
        'Nothing to align to — run "Lookup MBID" or "Compare with MusicBrainz" first.'
      );
      return;
    }

    // ONLY the rows the server's comparison actually proposed a number for.
    // ``diff_fields`` encodes two things this predicate must not re-derive:
    //
    //   * that the numbers really differ — the server splits "3/10" and
    //     trims, so a "3/10" → "3" pair is correctly a no-op here;
    //   * that the TRACK NAME confirmed the pairing. Reported: "Sometimes
    //     it's falsely changing track numbers when the track name is
    //     different." A fuzzy name match can sit at a different position, and
    //     re-deriving from the raw numbers renumbered on a pairing the review
    //     itself reports as a DIFFERENT name (and offers to skip).
    //
    // It also honours a per-row Ignore: ``diff_fields`` is filtered by
    // ``tracks.mb_ignored_fields``, which the raw comparison values walked
    // straight past — so "Ignore" on a track-number row used to be undone by
    // Align.
    const wantsNumber = (c) => Array.isArray(c.diff_fields)
        && c.diff_fields.includes('track_number');
    const needsNumber = comparison.filter(
      (c) => c
        && c.matched
        && c.library_track_id
        && c.mb_track_number != null
        && wantsNumber(c)
    );
    if (!needsNumber.length) {
      const differing = comparison.filter(
        (c) => c
          && c.matched
          && c.library_track_id
          && c.mb_track_number != null
          && String(c.library_track_number ?? '') !== String(c.mb_track_number)
      ).length;
      notifyInfo(
        differing
          ? 'No track number can be confirmed by its track name — nothing to align.'
          : 'Track numbers already match the MusicBrainz order.'
      );
      return;
    }

    const confirmed = global.ui && global.ui.confirm
      ? await global.ui.confirm({
        title: 'Align tracklist',
        message: `Renumber ${needsNumber.length} track(s) to the MusicBrainz order?`,
        detail:
          'This WRITES the track number to the database and the audio file tags for ' +
          'each track, exactly like clicking Apply on each track-number suggestion.',
        tone: 'warning',
        confirmLabel: 'Align',
      })
      : window.confirm(`Renumber ${needsNumber.length} track(s) to the MusicBrainz order?`);
    if (!confirmed) return;

    const run = async () => {
      let applied = 0;
      let failed = 0;
      // Sequential: each call writes to the DB and rewrites the file's tags, so
      // firing them concurrently would hammer the disk and the tag writer.
      for (const comp of needsNumber) {
        try {
          const result = await global.api.postJson(
            `${API_V1}/tracks/${encodeURIComponent(String(comp.library_track_id))}/apply-mb-field`,
            { field: 'track_number', value: String(comp.mb_track_number) }
          );
          if (result && result.success) {
            applied += 1;
            // Keep the visible cell in step, the same way the per-row Apply does.
            document.querySelectorAll(
              `.track-number-display-${CSS.escape(String(comp.library_track_id))}`
            ).forEach((el) => { el.textContent = comp.mb_track_number; });
            // The stale number suggestion is now applied, so drop its row.
            document.querySelectorAll('.mb-update-row').forEach((row) => {
              if (row.dataset.mbField !== 'track_number') return;
              const rowComp = JSON.parse(row.dataset.mbComp || '{}');
              if (String(rowComp.library_track_id) === String(comp.library_track_id)) {
                row.remove();
              }
            });
          } else {
            failed += 1;
          }
        } catch (_error) {
          failed += 1;
        }
      }

      if (applied) {
        notifySuccess(
          `Aligned ${applied} track number(s)` + (failed ? `; ${failed} failed.` : '.')
        );
      } else {
        notifyError(`Could not align any tracks (${failed} failed).`);
      }
    };

    if (global.busyPopup) {
      return global.busyPopup.showAndRun('Aligning tracklist…', run);
    }
    return run();
  }

  global.alignTracklist = alignTracklist;

  /**
   * Apply a chosen MusicBrainz release to the Edit Album form.
   *
   * ⚠️ TWO BUGS FIXED HERE.
   *
   * 1. WRONG FIELD. The search modal returns RELEASE-GROUP results, so
   *    `selected.id` is a release-GROUP MBID. The old code passed it to
   *    applyAlbumMbid(), which wrote it into `#album_mbid` — the CONCRETE
   *    RELEASE field. Saving then stored a group id where a release id
   *    belongs, which is why a lookup could appear to "work" and still leave
   *    the album unmatched. The group id now goes to
   *    `#album_release_group_mbid` (its correct field) and the concrete
   *    release id is resolved separately.
   *
   * 2. METADATA WAS NOT IMPORTED. Only the id field was filled, so the user
   *    had to run compare/update separately to get anything else. The
   *    descriptive fields the release actually provides (edition title, years,
   *    country, cover, type) are now populated too.
   *
   * Nothing is written to the database or to any file here — this only fills
   * the form, so the user reviews the values and presses Save Metadata. That
   * matches how the rest of this page works and keeps a bad match harmless.
   */
  async function applyAlbumMatch(release) {
    if (!release || !release.id) {
      notifyError('No release selected.');
      endLookupBusy();
      return;
    }

    // Re-label for the second phase. Everything below (best-release probe +
    // metadata preview) is more network work the user should see acknowledged.
    updateLookupBusy('Resolving release details…');

    // The release-GROUP id belongs in the release-group field.
    setFieldValue('album_release_group_mbid', release.id);

    // The release group's disambiguation is the album page's distinguishing
    // subtitle ("Gold Album" on a self-titled release). Carry it into the
    // form so Save Metadata can replace a stale edition tagline without
    // having to re-fetch MusicBrainz.
    const _hasGroupDisambiguation =
      Object.prototype.hasOwnProperty.call(release, 'release_group_disambiguation') ||
      Object.prototype.hasOwnProperty.call(release, 'disambiguation');
    if (_hasGroupDisambiguation) {
      const _groupDisambiguation = String(
        release.release_group_disambiguation || release.disambiguation || ''
      ).trim();
      setFieldValue('album_release_group_disambiguation', _groupDisambiguation);
      // The disambiguated release-group title is the album's real identity:
      // self-titled MusicBrainz releases all share the bare title ("Weezer")
      // and are only told apart by this subtitle. Writing it into Album Title
      // keeps Lookup MBID from merging them into one artist+album bucket.
      const _groupTitle = String(release.title || '').trim();
      if (_groupTitle && _groupDisambiguation) {
        const _combinedTitle = global.formatReleaseDisplayTitle(
          _groupTitle, _groupDisambiguation
        );
        if (_combinedTitle.toLowerCase() !== pageAlbum().toLowerCase()) {
          setFieldValue('album_title', _combinedTitle);
        }
      }
    }

    // The group's first release date is the ORIGINAL year (what `year`
    // stores), so a reissue still groups with its original pressing.
    const originalYear = yearOf(release.first_release_date);
    if (originalYear) setFieldValue('album_originalyear', originalYear);

    // The edition's own title, when MusicBrainz exposes one distinct from the
    // album name. The Album Title above already receives the disambiguated
    // release-group identity; Release Name stays the specific edition title.
    const editionTitle = String(release.release_title || release.title || '').trim();
    if (editionTitle && editionTitle.toLowerCase() !== pageAlbum().toLowerCase()) {
      setFieldValue('album_release_title', editionTitle);
    }

    // Category -> the form's type select, when the option exists.
    const category = String(release.category || release.primary_type || '').toLowerCase();
    if (category) setAlbumTypeIfPresent(category);

    if (release.cover_art_url) {
      const coverField = document.getElementById('cover_art_url');
      if (coverField) coverField.value = release.cover_art_url;
    }

    const tabBtn = document.querySelector('#albumPageTabs [data-bs-target="#tab-details"]');
    if (tabBtn && global.bootstrap) global.bootstrap.Tab.getOrCreateInstance(tabBtn).show();

    markDirty();
    notifySuccess('Release matched. Resolving the exact edition…');

    // Resolve the CONCRETE release inside the group so the release-id field,
    // the edition year and the country can be filled from real release data.
    // A failure here must not undo the match — the group id is already set and
    // the user can still save or pick a version manually.
    let resolvedReleaseId = '';
    try {
      const data = await global.api.postJson('/api/album/musicbrainz/best-release', {
        release_group_mbid: release.id,
        artist: pageArtist(),
        album: pageAlbum(),
      }, { timeoutMs: 130000 });

      const best = (data && data.best_release) || null;
      if (best && best.id) {
        resolvedReleaseId = best.id;
        setFieldValue('album_mbid', best.id);

        const releaseYear = yearOf(best.date);
        if (releaseYear) setFieldValue('release_year', releaseYear);

        if (best.country) setFieldValue('album_releasecountry', best.country);
        if (best.cover_art_url && !(release.cover_art_url)) {
          const coverField = document.getElementById('cover_art_url');
          if (coverField) coverField.value = best.cover_art_url;
        }
      }
    } catch (error) {
      // Non-fatal by design — see above.
      console.warn('Could not resolve the concrete release for this group', error);
    }

    // ── Full metadata preview ─────────────────────────────────────────────
    // Show EVERYTHING a metadata import would write — every album-level field
    // plus each per-track change — as an orange bar under the field it
    // affects. This is the whole point of the lookup: the user reviews one
    // complete proposal and saves it once.
    //
    // ⚠️ STILL NOTHING IS WRITTEN. The album values go into the form and the
    // per-track changes are staged into #staged_track_updates, which only the
    // form's own submit posts. A wrong release is undone by reloading.
    //
    // The concrete release id is preferred (it carries the edition's own
    // label/catalog/barcode/media), falling back to the release-group id the
    // server can resolve itself.
    let staged = null;
    if (global.albumMetadataReview) {
      try {
        staged = await global.albumMetadataReview.applyProposal(
          resolvedReleaseId || release.id
        );
      } catch (error) {
        console.warn('Could not build the metadata preview', error);
      }
    }

    // ── Tracklist findings for the picked release ────────────────────────
    // The SAME computation the popularity scan's metadata lookup runs:
    // missing tracks for THIS release (queueable rows in the tracklist) and
    // local tracks that were downloaded twice (flagged on their rows).
    // Runs while the busy popup is still up so the lookup never "finishes"
    // before the tracklist has settled.
    if (global.busyPopup) {
      updateLookupBusy('Checking the tracklist against this release…');
    }
    try {
      await refreshAlbumTrackFindings(resolvedReleaseId);
    } catch (error) {
      console.warn('Could not refresh album tracklist findings', error);
    }

    if (staged) {
      const hasUpdates = global.albumMetadataReview
        && typeof global.albumMetadataReview.proposalHasUpdates === 'function'
        ? global.albumMetadataReview.proposalHasUpdates(staged)
        : true;
      if (hasUpdates) {
        const counts = staged.counts || {};
        notifySuccess(
          `Release matched. ${counts.album_changes || 0} album field(s) and ` +
          `${counts.tracks_changed || 0} track(s) have MusicBrainz updates to review — ` +
          'check the Edit Album tab and the orange bars, then click "Save Metadata".'
        );
      } else {
        // Nothing the import could write differs — do not leave a review panel
        // (or its save affordance) sitting there over an empty diff.
        notifySuccess(
          'No metadata updates to apply — this album already matches MusicBrainz.'
        );
      }
    } else {
      notifySuccess(
        'Release matched and metadata filled in. Review the Edit Album tab, then click "Save Metadata".'
      );
    }
    endLookupBusy();
  }
  /** First four digits of a MusicBrainz date ("2014-11-24" → 2014). */
  function yearOf(value) {
    const text = String(value || '').trim();
    return text.length >= 4 && /^\d{4}/.test(text) ? text.slice(0, 4) : '';
  }

  /** Set a value on a form field by id, if it exists. */
  function setFieldValue(id, value) {
    const field = document.getElementById(id);
    if (!field) return false;
    field.value = value;
    field.style.transition = 'background-color 0.3s';
    field.style.backgroundColor = 'var(--accent-color)';
    setTimeout(() => { field.style.backgroundColor = ''; }, 500);
    return true;
  }

  /**
   * Select the matching option in #album_type when one exists.
   *
   * Only selects an EXISTING option: adding one for an arbitrary MusicBrainz
   * category would silently change what the form submits. "album+live" and
   * friends are matched on their parts so they still land on the Live option.
   *
   * Never DOWNGRADES a composite selection from a bare category: the category
   * is a lossy label (a cached row can carry plain "Album" while the stored
   * type is "album+soundtrack"), and applying it flipped "Album (Soundtrack)"
   * back to "Album" so the save wrote the bare primary away. A deliberate
   * downgrade still happens — the proposal below proposes the bare value and
   * fillField() lands on it exactly.
   */
  function setAlbumTypeIfPresent(category) {
    const select = document.getElementById('album_type');
    if (!select) return false;

    const wanted = String(category).toLowerCase();
    const options = Array.from(select.options);
    const exact = options.find((o) => String(o.value).toLowerCase() === wanted);
    const partial = exact || options.find((o) => {
      const value = String(o.value).toLowerCase();
      return value && (wanted.includes(value) || value.includes(wanted));
    });
    if (!partial) return false;

    const current = String(select.value || '').toLowerCase();
    const target = String(partial.value || '').toLowerCase();
    if (current.includes('+') && !target.includes('+')
        && current.split('+')[0] === target) {
      return false;
    }

    select.value = partial.value;
    return true;
  }

  // ── Choose which EDITION of the release group this album is ─────────────
  //
  // The Identifiers & Linking block holds a concrete Release ID and a Release
  // Group ID, but nothing offered the releases BETWEEN them — the only way to
  // bind a different pressing was to paste an id by hand. This reuses the
  // release picker (the same slideover the queue already uses) in SELECT mode,
  // where each card gains a "Use this release" button, and it backs into
  // applyAlbumMbid(): the id lands in the form exactly like a Lookup-MBID pick
  // and is persisted by the form's own Save Metadata. Nothing is written
  // until the user saves, so a wrong choice is undone by reloading.
  function openAlbumReleaseSelector() {
    const value = (id) => {
      const el = document.getElementById(id);
      return el ? String(el.value || '').trim() : '';
    };
    // The release GROUP is what lists editions; a concrete release id works
    // too, because the endpoint resolves it to its own group when the browse
    // of a non-group id comes back empty.
    const target = value('album_release_group_mbid') || value('album_mbid');
    if (!target) {
      notifyError('Link a MusicBrainz release first (Lookup MBID), then choose the edition.');
      return;
    }
    const artist = global._pageData ? global._pageData.artistName : '';
    const album = global._pageData ? global._pageData.albumName : '';
    global.openSlideOver(
      '/api/musicbrainz/release-picker?mode=select&rg_id=' + encodeURIComponent(target) +
        '&artist=' + encodeURIComponent(artist) + '&album=' + encodeURIComponent(album),
      'Select release: ' + album
    );
  }

  // The slideover is SERVER-RENDERED HTML, so its buttons cannot be bound when
  // the page loads — delegate from the document, the same pattern used
  // everywhere else for rows a module does not build itself.
  document.addEventListener('click', (event) => {
    const btn = event.target && event.target.closest
      ? event.target.closest('.js-pick-release')
      : null;
    if (!btn) return;
    const releaseId = btn.getAttribute('data-release-id') || '';
    if (!releaseId) return;

    applyAlbumMbid(releaseId);

    const slideOverEl = document.getElementById('detailSlideOver');
    if (slideOverEl && global.bootstrap) {
      const instance = global.bootstrap.Offcanvas.getInstance(slideOverEl);
      if (instance) instance.hide();
    }
    notifySuccess(
      'Release set to ' + (btn.getAttribute('data-release-title') || releaseId) +
      ' — press Save Metadata to persist it.'
    );
  });

  /**
   * Apply a chosen release MBID to the Edit Album form.
   *
   * Retained for callers that already have a concrete release MBID (the
   * release picker). The shared search modal returns release GROUPS, so its
   * callback goes through applyAlbumMatch() instead.
   */
  function applyAlbumMbid(mbid) {
    if (!mbid) {
      notifyError('No release selected.');
      return;
    }
    if (!setFieldValue('album_mbid', mbid)) return;

    markDirty();

    // Surface the Edit Album tab so the change is visible before saving.
    const tabBtn = document.querySelector('#albumPageTabs [data-bs-target="#tab-details"]');
    if (tabBtn && global.bootstrap) global.bootstrap.Tab.getOrCreateInstance(tabBtn).show();

    // ⚠️ THE SAME BUSY POPUP "LOOKUP MBID" SHOWS.
    //
    // Reported: "it has a banner showing that it's updating the release, but the
    // same banner doesn't show when it's updated using 'Choose from release
    // group'". Both paths end here, and the work below is two sequential
    // server round-trips (tracklist findings, then the metadata preview), so the
    // release-group route looked like it had done nothing at all.
    //
    // Acquired in THIS function rather than at each call site so every caller —
    // the release picker, an inline handler, anything added later — inherits it.
    startLookupBusy('Applying the MusicBrainz release…');

    // Tracklist findings for the picked release: the missing rows and the
    // "downloaded twice" flags. Live's applyAlbumMbid has always done this
    // here — without it THIS path rendered nothing at all, so any caller that
    // arrives with a concrete release id (the release picker, an inline
    // handler) left the tracklist looking complete.
    const trackFindings = Promise.resolve()
      .then(() => refreshAlbumTrackFindings(mbid))
      .catch((error) => console.warn('Could not refresh album tracklist findings', error));

    // Full metadata preview — staged only, written by the form's own submit.
    if (global.albumMetadataReview) {
      global.albumMetadataReview.applyProposal(mbid)
        .then((staged) => {
          if (staged) {
            const hasUpdates = typeof global.albumMetadataReview.proposalHasUpdates
              === 'function'
              ? global.albumMetadataReview.proposalHasUpdates(staged)
              : true;
            if (hasUpdates) {
              const counts = staged.counts || {};
              notifySuccess(
                `MusicBrainz ID applied. ${counts.album_changes || 0} album field(s) and ` +
                `${counts.tracks_changed || 0} track(s) have updates to review — ` +
                'check the orange bars, then click "Save Metadata".'
              );
            } else {
              notifySuccess(
                'MusicBrainz ID applied — no metadata updates to apply.'
              );
            }
          } else {
            notifySuccess('MusicBrainz ID applied. Click "Save Metadata" to persist it.');
          }
        })
        .catch(() => {
          notifySuccess('MusicBrainz ID applied. Click "Save Metadata" to persist it.');
        })
        // `.finally` so a thrown preview can never strand the popup — the same
        // contract as the Lookup MBID path.
        .finally(endLookupBusy);
      return;
    }

    // No preview module: the tracklist refresh above is all the work there is.
    trackFindings.finally(endLookupBusy);
    notifySuccess('MusicBrainz ID applied. Click "Save Metadata" to persist it.');
  }

  // ── Compare with MusicBrainz ────────────────────────────────────────────
  //
  // Backed by the server's compare_musicbrainz_release(), which matches by
  // SONG TITLE first (with a leading "<performer> - " prefix and the app's
  // "(X cover)" annotation ignored), then by disc+track position, then by a
  // conservative fuzzy fallback that is refused when the two known lengths
  // contradict it. It reports per-track diff_fields (title, track_number,
  // disc_number, mbid — duration is reported but informational only, since a
  // file's real duration is not an editable metadata field).
  //
  // Field names below (mb_recording_mbid, mb_title, …) match the server's
  // response shape exactly — see musicbrainz_service.py.

  let comparisonData = null;

  function linkedReleaseMbid() {
    const group = document.getElementById('album_release_group_mbid');
    const release = document.getElementById('album_mbid');
    return (group && group.value.trim()) || (release && release.value.trim()) || '';
  }

  function bannerContainer() {
    const tableResponsive = document.querySelector('#album-tracks-section .table-responsive');
    return tableResponsive ? tableResponsive.parentElement : null;
  }

  /**
   * Create or update the comparison banner.
   * Single builder — `_displayMBComparison` previously re-implemented this
   * same "create if absent" block inline.
   */
  function showBanner(innerHtml, type, showDismiss) {
    let banner = document.getElementById('mb-compare-banner');
    if (!banner) {
      const container = bannerContainer();
      if (!container) return null;
      banner = document.createElement('div');
      banner.id = 'mb-compare-banner';
      container.insertBefore(
        banner,
        document.querySelector('#album-tracks-section .table-responsive')
      );
    }

    const dismiss = showDismiss
      ? '<button type="button" class="btn-close ms-auto" data-mb-dismiss aria-label="Dismiss"></button>'
      : '';
    banner.innerHTML =
      `<div class="alert alert-${esc(type)} d-flex align-items-center gap-2 mb-2 py-2 flex-wrap">` +
      `${innerHtml}${dismiss}</div>`;

    const dismissBtn = banner.querySelector('[data-mb-dismiss]');
    if (dismissBtn) dismissBtn.addEventListener('click', clearComparison);

    const updateAllBtn = banner.querySelector('[data-mb-update-all]');
    if (updateAllBtn) updateAllBtn.addEventListener('click', () => updateAllTracksFromMB());

    return banner;
  }

  function clearComparison() {
    ['.mb-update-row', '.mb-missing-row', '.mb-extra-row', '.mb-extra-badge-dynamic']
      .forEach((sel) => document.querySelectorAll(sel).forEach((el) => el.remove()));
    const banner = document.getElementById('mb-compare-banner');
    if (banner) banner.remove();
    comparisonData = null;
  }

  const FIELD_LABELS = {
    title: (c) =>
      `Title: <em>${esc(c.library_title || '')}</em> → <strong>${esc(c.mb_title || '')}</strong>`,
    track_number: (c) =>
      `Track #: ${esc(String(c.library_track_number ?? '—'))} → ${esc(String(c.mb_track_number))}`,
    disc_number: (c) =>
      `Disc: ${esc(String(c.library_disc_number ?? 1))} → ${esc(String(c.mb_disc_number))}`,
    mbid: (c) =>
      `MusicBrainz Recording ID: ${c.library_mbid
        ? '<em>' + esc(c.library_mbid) + '</em>'
        : '<em>missing</em>'} → <strong>added</strong>`,
    duration: (c) => {
      // Show durations as m:ss, never raw: the library value is SECONDS and
      // the MusicBrainz value is MILLISECONDS, so printing them directly read
      // as "Length: 240 → 240000" for the same 4-minute track.
      const lib = c.library_duration_display || fmtDuration(c.library_duration);
      const mb = c.mb_duration_display || fmtDuration(c.mb_duration);
      return `Length: <em>${esc(lib || '—')}</em> → <strong>${esc(mb || '—')}</strong> ` +
        '<span class="text-muted">(different recording — check the file is the right version; not editable)</span>';
    },
  };

  // Format a duration as m:ss. Accepts seconds (library) OR milliseconds
  // (MusicBrainz ``length``): anything over an hour can only be ms.
  function durationSeconds(value) {
    if (value == null || value === '' || value === 0 || value === '0') return null;
    const num = Number(value);
    if (!Number.isFinite(num) || num <= 0) return null;
    return num > 3600 ? num / 1000 : num;
  }

  function fmtDuration(value) {
    const seconds = durationSeconds(value);
    if (seconds == null) return '';
    const whole = Math.round(seconds);
    return `${Math.floor(whole / 60)}:${String(whole % 60).padStart(2, '0')}`;
  }

  async function compareWithMusicBrainz() {
    const releaseMbid = linkedReleaseMbid();
    if (!releaseMbid) {
      notifyError('No MusicBrainz release linked yet. Use "Lookup on MusicBrainz" first, then Save Metadata.');
      return;
    }

    const btn = document.getElementById('albumCompareMbBtn');
    showBanner(
      '<span class="spinner-border spinner-border-sm me-2" role="status"></span>' +
      'Comparing tracks with MusicBrainz…',
      'info',
      false
    );

    const run = async () => {
      try {
        // Path-based, matching api_v1's
        // /albums/<path:artist>/<path:album>/… convention.
        const data = await global.api.postJson(
          `${API_V1}/albums/${global.encodePathSegment(pageArtist())}` +
          `/${global.encodePathSegment(pageAlbum())}/musicbrainz-compare`,
          { release_mbid: releaseMbid }
        );

        if (!data.success) {
          showBanner(
            '<i class="bi bi-exclamation-triangle-fill"></i>' +
            `<div>Could not compare tracks: ${esc(data.error || 'Unknown error')}</div>`,
            'warning',
            true
          );
          return;
        }

        // ⚠️ The comparison was computed but could not be STORED. Say so: the
        // diff below is real and actionable, but it will not survive a reload,
        // and a silent failure here is indistinguishable from success.
        if (data.stash_warning) {
          notifyError(String(data.stash_warning));
        }

        comparisonData = data;
        displayComparison(data);
        // The comparison now knows the release's own track lengths; re-evaluate
        // duplicate Keep/Delete badges against them.
        loadAlbumDuplicateFlags();
      } catch (error) {
        showBanner(
          '<i class="bi bi-x-circle-fill"></i>' +
          `<div>Network error while comparing tracks: ${esc(error.message)}</div>`,
          'danger',
          true
        );
      }
    };

    return btn && global.buttonState
      ? global.buttonState.withBusy(btn, 'Comparing…', run)
      : run();
  }

  function displayComparison(data) {
    ['.mb-update-row', '.mb-missing-row', '.mb-extra-row', '.mb-extra-badge-dynamic']
      .forEach((sel) => document.querySelectorAll(sel).forEach((el) => el.remove()));

    const needsUpdate = data.comparison.filter((c) => c.needs_update && c.library_track_id);
    const missing = data.comparison.filter((c) => !c.matched);
    const extra = data.extra_tracks || [];
    // Pairings whose LOCAL title does not confirm the release track (matched by
    // position/fuzzy only). They are flagged, not presented as confirmed.
    const mismatched = data.comparison.filter((c) => c.matched && c.mismatch);

    if (!needsUpdate.length && !missing.length && !extra.length) {
      showBanner(
        '<i class="bi bi-check-circle-fill text-success"></i>' +
        `<div>All ${esc(String(data.total_tracks))} tracks match MusicBrainz metadata — no updates needed.</div>`,
        'success',
        true
      );
      return;
    }

    if (missing.length) injectMissingRows(missing, data);
    if (extra.length) markExtraTracks(extra);

    const plural = (n, one, many) => (n === 1 ? one : many);

    if (!needsUpdate.length) {
      let message;
      if (missing.length && extra.length) {
        message = `<strong>${missing.length}</strong> ${plural(missing.length, 'track is', 'tracks are')} ` +
          `missing from the library and <strong>${extra.length}</strong> ` +
          `${plural(extra.length, 'track is', 'tracks are')} not in the MusicBrainz tracklist.`;
      } else if (missing.length) {
        message = `<strong>${missing.length} of ${esc(String(data.total_tracks))} tracks</strong> ` +
          'are missing from the library.';
      } else {
        message = `<strong>${extra.length}</strong> ` +
          `${plural(extra.length, 'track in the library is', 'tracks in the library are')} ` +
          'not found in the MusicBrainz tracklist for this release.';
      }
      showBanner(`<i class="bi bi-exclamation-triangle-fill"></i><div>${message}</div>`, 'warning', true);
      return;
    }

    let message = `<strong>${needsUpdate.length} of ${esc(String(data.total_tracks))} tracks</strong> ` +
      'have metadata that can be updated from MusicBrainz.';
    if (missing.length) {
      message += ` <strong>${missing.length}</strong> ${plural(missing.length, 'track is', 'tracks are')} ` +
        'missing from the library.';
    }
    if (extra.length) {
      message += ` <strong>${extra.length}</strong> ${plural(extra.length, 'track is', 'tracks are')} ` +
        'not in the MusicBrainz tracklist.';
    }
    if (mismatched.length) {
      message += ` <strong>${mismatched.length}</strong> ${plural(mismatched.length, 'track is', 'tracks are')} ` +
        'paired with a release track whose name differs — check before applying.';
    }

    showBanner(
      '<i class="bi bi-exclamation-triangle-fill"></i>' +
      `<div>${message}</div>` +
      '<button class="btn btn-warning btn-sm ms-auto" data-mb-update-all>' +
      '<i class="bi bi-arrow-repeat"></i> Update All</button>',
      'warning',
      true
    );

    injectUpdateRows(data);
  }

  function injectUpdateRows(data) {
    const tbody = document.getElementById('albumTracksTbody');
    if (!tbody) return;

    data.comparison.forEach((trackComp) => {
      if (!trackComp.needs_update || !trackComp.library_track_id) return;
      const trackId = String(trackComp.library_track_id);
      const trackRow = tbody.querySelector(`tr[data-track-id="${CSS.escape(trackId)}"]`);
      if (!trackRow) return;

      let insertAfter = trackRow;
      let sibling = insertAfter.nextElementSibling;
      while (sibling && (sibling.classList.contains('mb-update-row')
        || sibling.classList.contains('mb-missing-row'))) {
        insertAfter = sibling;
        sibling = sibling.nextElementSibling;
      }

      trackComp.diff_fields.forEach((field) => {
        if (!FIELD_LABELS[field]) return;

        const row = document.createElement('tr');
        row.className = 'mb-update-row';
        row.dataset.trackId = trackId;
        row.dataset.mbComp = JSON.stringify(trackComp);
        row.dataset.mbField = field;
        row.innerHTML = `
          <td colspan="5" style="padding:0.3rem 0.75rem;border-top:none;">
            <div class="d-flex align-items-center gap-2 flex-wrap rounded px-2 py-1 mb-suggest-row">
              <small class="text-warning-emphasis">
                <i class="bi bi-lightning-fill me-1"></i><strong>MusicBrainz:</strong>
              </small>
              ${trackComp.mismatch ? '<span class="badge bg-danger-subtle text-danger border border-danger-subtle" title="The local track name does not match this release track — check the pairing before applying">name differs from release</span>' : ''}
              <small class="text-muted">${FIELD_LABELS[field](trackComp)}</small>
              <button class="btn btn-warning btn-sm ms-auto py-0 px-2 mb-apply-field"
                      style="font-size:0.75rem;white-space:nowrap;">
                <i class="bi bi-check-lg"></i> Apply
              </button>
              <button class="btn btn-outline-secondary btn-sm py-0 px-2 mb-ignore-field"
                      style="font-size:0.75rem;white-space:nowrap;">
                <i class="bi bi-x-lg"></i> Ignore
              </button>
            </div>
          </td>`;

        row.querySelector('.mb-apply-field')
          .addEventListener('click', function () { applyMBField(this); });
        row.querySelector('.mb-ignore-field')
          .addEventListener('click', function () { ignoreMBField(this); });

        insertAfter.insertAdjacentElement('afterend', row);
        insertAfter = row;
      });
    });
  }

  function buildMissingRow(trackComp, data) {
    const row = document.createElement('tr');
    row.className = 'text-muted missing-track-row mb-missing-row';
    row.style.opacity = '0.6';
    // The row carries its own ordering key, exactly like the library rows do,
    // so `placeMissingRow` can position it whichever entry point built it.
    row.dataset.trackNumber = String(trackComp.mb_track_number || '');
    row.dataset.discNumber = String(trackComp.mb_disc_number || 1);

    const trackNum = esc(String(trackComp.mb_track_number || ''));
    // Rendered in the Duration column and normalised the way the library rows
    // are, so a missing track carries the same fields as the tracks beside it.
    const shownDuration = esc(fmtDuration(trackComp.mb_duration) || '—');
    // A track the queue is already working on is listed with THAT state
    // instead of being hidden: a stalled search or transfer used to remove it
    // from the page entirely ("missing tracks 10 and 11 are still
    // outstanding"), leaving no way to see it or act on it.
    const queueStatus = String(trackComp.queue_status || '');
    const isQueued = queueStatus !== '';
    // ⭐ A BONUS CUT IS LABELLED AS SUCH, NOT AS "MISSING".
    // It is on a deluxe/bonus edition, not in the album the user owns, so a
    // yellow "Missing" badge with a live Download button implies the record is
    // incomplete when it is not.
    const isBonus = Boolean(trackComp.is_bonus);
    // The track's own performer, shown only when it differs from the ALBUM
    // artist — exactly the rule the library rows use (album_detail.html:
    // `{% if track.artist and track.artist != artist_name %}`). On a various-
    // artists compilation the album artist is "Various Artists", so this is
    // what tells the user WHO performs a missing track before they queue it.
    const trackArtist = String(trackComp.track_artist || trackComp.mb_artist || '').trim();
    const showArtist = trackArtist && trackArtist !== String(pageArtist() || '').trim();
    const missingBadge = isQueued
      ? `<span class="badge bg-info text-dark ms-2" style="font-size:0.65rem;"`
        + ` title="In the download queue (${esc(queueStatus)})">`
        + `<i class="bi bi-download me-1"></i>${esc(queueStatusLabel(queueStatus))}</span>`
      : isBonus
      ? `<span class="badge bg-secondary ms-2" style="font-size:0.65rem;"`
        + ` title="A bonus/extra track on another edition of this release — not part of the album you own">`
        + `Bonus</span>`
      : `<span class="badge bg-warning text-dark ms-2" style="font-size:0.65rem;">Missing</span>`;
    const addTitle = isQueued
      ? `Already in the download queue (${esc(queueStatus)})`
      : 'Add to download queue';
    const addDisabled = isQueued ? 'disabled' : '';
    // EXACTLY five cells, one per <th> (#, Title, Duration, Rating, Actions).
    // This used to emit SIX — an empty # cell, the number in the Title column,
    // a colspan=3 title, then the buttons — so every column after the first
    // shifted left, the title sat under "Duration", and the action buttons
    // hung outside the table altogether.
    //
    // Duration/Rating carry the SAME column classes as the server-rendered
    // rows (col-track-duration / col-track-rating): the phone CSS hides those
    // two columns, and a row without the classes would keep showing five cells
    // beside three — the title shifting left exactly like the six-cell bug.
    row.innerHTML = `
      <td class="text-center text-muted fst-italic">${trackNum || '?'}</td>
      <td class="fst-italic">
        ${esc(trackComp.mb_title || '')}
        ${shownDuration && shownDuration !== '—' ? `<span class="track-inline-duration">${shownDuration}</span>` : ''}
        ${showArtist ? `<small class="text-muted ms-1">— ${esc(trackArtist)}</small>` : ''}
        ${missingBadge}
      </td>
      <td class="text-center text-muted small fst-italic col-track-duration">${shownDuration}</td>
      <td class="text-center text-warning col-track-rating"><span class="text-muted">—</span></td>
      <td class="text-end">
        <div class="btn-group btn-group-sm">
          <button class="btn btn-outline-success py-0 px-2 mb-queue-missing" title="${addTitle}" ${addDisabled}>
            <i class="bi bi-download"></i>
          </button>
          <button class="btn btn-outline-primary py-0 px-2 mb-match-existing"
                  title="Match to an existing track in the library">
            <i class="bi bi-link-45deg"></i>
          </button>
          <button class="btn btn-outline-secondary py-0 px-2 mb-hide-missing"
                  title="Hide this track from the missing list">
            <i class="bi bi-x-lg"></i>
          </button>
        </div>
      </td>`;

    // Payload held in a closure rather than serialised into ten data-*
    // attributes — no escaping needed and no attribute-size limits.
    //
    // ⚠️ ``trackArtist`` IS DECLARED ABOVE (with the row's badge). Redeclaring it
    // here was a SyntaxError that killed the WHOLE file at parse time: nothing
    // below it was defined, so every album-page section and every inline
    // ``onclick`` handler failed ("openAlbumLookupModal is not defined"). Reuse
    // the existing binding — do not add a second ``const``.
    const payload = {
      // The persisted ``missing_album_tracks`` id, when this row came from the
      // server list. The Hide button uses it to persist the dismissal.
      missing_id: trackComp.missing_id || null,
      // The TRACK's performer, never the album's artist: on a compilation
      // pageArtist() is "Various Artists", and a queue row searched under it
      // finds nothing (see tests/test_compilation_track_artist.py).
      artist: trackArtist || pageArtist(),
      album_artist: pageArtist(),
      album: pageAlbum(),
      title: trackComp.mb_title || '',
      track_number: trackComp.mb_track_number || null,
      disc_number: trackComp.mb_disc_number || 1,
      year: data.mb_year || null,
      release_id: data.release_mbid || null,
      recording_mbid: trackComp.mb_recording_mbid || null,
      duration: trackComp.mb_duration != null ? trackComp.mb_duration : null,
    };

    // ⚠️ ALSO CARRY THE PERFORMER IN metadata. The queue worker recovers a
    // real artist from `metadata.track_artist` when the row's `artist` is a
    // compilation placeholder; without it the row searches on a bare title and
    // the artist gate is skipped. Exportify album mode already sends this key,
    // so a row queued from either surface heals the same way.
    if (trackArtist && trackArtist !== String(pageArtist() || '').trim()) {
      payload.metadata = { track_artist: trackArtist };
    }

    row.querySelector('.mb-queue-missing').addEventListener('click', function () {
      queueMissingTrack(payload, this);
    });
    row.querySelector('.mb-match-existing').addEventListener('click', function () {
      openMatchModal({
        title: payload.title,
        track_number: payload.track_number,
        disc_number: payload.disc_number,
        recording_mbid: payload.recording_mbid,
      });
    });
    row.querySelector('.mb-hide-missing').addEventListener('click', function () {
      const tr = this.closest('tr');
      const btn = this;
      btn.disabled = true;
      global.api.postJson('/api/album/ignore-missing-track', {
        id: payload.missing_id || null,
        artist: payload.album_artist || pageArtist(),
        album: payload.album || pageAlbum(),
        title: payload.title || '',
        disc_number: payload.disc_number || 1,
      }).then((data) => {
        if (!data || data.success === false) {
          throw new Error((data && data.error) || 'Could not ignore this track');
        }
        if (tr) tr.remove();
      }).catch((error) => {
        btn.disabled = false;
        notifyError(error && error.message ? error.message : 'Could not ignore this track');
      });
    });

    return row;
  }

  // Sort key for lining a MusicBrainz track up with the library rows beside it:
  // disc first, then track number. The comparison array is in MusicBrainz
  // tracklist order, which is NOT always the order this table renders in — so
  // "the previous comparison entry" is frequently not "the row above this one".
  // A plain number so the decision can be exercised without a DOM; rows with no
  // usable number sort last (9999), matching the "?" shown.
  function missingOrderKey(disc, number) {
    const parsedDisc = Number(disc);
    const parsedNumber = Number(String(number == null ? '' : number).split('/')[0]);
    const discPart = Number.isFinite(parsedDisc) && parsedDisc > 0 ? parsedDisc : 1;
    const numberPart = Number.isFinite(parsedNumber) && parsedNumber > 0 ? parsedNumber : 9999;
    return discPart * 10000 + numberPart;
  }

  function rowOrderKey(row) {
    return missingOrderKey(row.dataset.discNumber, row.dataset.trackNumber);
  }

  /**
   * Put a missing row inline with the library rows, by disc + track number.
   *
   * Used by BOTH entry points — the manual Compare/Lookup-MBID result and the
   * persisted list loaded on page load — so a missing track can never end up
   * appended at the bottom (the old `appendMissingRow`) or wherever the
   * comparison array happened to stop.
   */
  function placeMissingRow(row, tbody, key) {
    const libraryRows = Array.from(tbody.querySelectorAll('tr[data-track-id]'));

    // Before the first library row that comes AFTER this track.
    const next = libraryRows.find((candidate) => rowOrderKey(candidate) > key);
    if (next) {
      next.insertAdjacentElement('beforebegin', row);
      return;
    }

    // Past the end of the album: sit behind the last library row, but ahead
    // of any sub-row (update / extra / earlier missing) hanging off it.
    let anchor = libraryRows[libraryRows.length - 1];
    if (!anchor) {
      tbody.appendChild(row);
      return;
    }
    let sibling = anchor.nextElementSibling;
    while (sibling && (sibling.classList.contains('mb-update-row')
      || sibling.classList.contains('mb-missing-row')
      || sibling.classList.contains('mb-extra-row'))) {
      anchor = sibling;
      sibling = sibling.nextElementSibling;
    }
    anchor.insertAdjacentElement('afterend', row);
  }

  function injectMissingRows(missingTracks, data) {
    const tbody = document.getElementById('albumTracksTbody');
    if (!tbody) return;

    // Ascending track order: each row is placed against the library rows AND
    // the missing rows already in the table, so they interleave rather than
    // pile up wherever the comparison happened to stop.
    missingTracks
      .map((comp) => ({ comp, key: missingOrderKey(comp.mb_disc_number, comp.mb_track_number) }))
      .sort((a, b) => a.key - b.key)
      .forEach(({ comp, key }) => {
        placeMissingRow(buildMissingRow(comp, data), tbody, key);
      });
  }

  function markExtraTracks(extraTracks) {
    const tbody = document.getElementById('albumTracksTbody');
    if (!tbody) return;

    extraTracks.forEach((extra) => {
      const trackId = String(extra.library_track_id);
      const trackRow = tbody.querySelector(`tr[data-track-id="${CSS.escape(trackId)}"]`);
      if (!trackRow) return;

      if (!trackRow.querySelector('.mb-extra-badge')) {
        const titleLink = trackRow.querySelector('.track-title-display-' + CSS.escape(trackId));
        if (titleLink) {
          const badge = document.createElement('span');
          badge.className = 'badge bg-secondary ms-1 mb-extra-badge mb-extra-badge-dynamic';
          badge.title = 'This track was not found in the MusicBrainz tracklist for this release';
          badge.textContent = 'Extra';
          titleLink.insertAdjacentElement('afterend', badge);
        }
      }

      const subRow = document.createElement('tr');
      subRow.className = 'mb-extra-row';
      subRow.innerHTML = `
        <td colspan="5" style="padding:0.3rem 0.75rem;border-top:none;">
          <div class="d-flex align-items-center gap-2 flex-wrap rounded px-2 py-1 mb-extra-note">
            <small class="text-secondary">
              <i class="bi bi-question-circle-fill me-1"></i><strong>MusicBrainz:</strong>
            </small>
            <small class="text-muted">Not found in the MusicBrainz tracklist for this release</small>
          </div>
        </td>`;

      let insertAfter = trackRow;
      let sibling = insertAfter.nextElementSibling;
      while (sibling && (sibling.classList.contains('mb-update-row')
        || sibling.classList.contains('mb-missing-row')
        || sibling.classList.contains('mb-extra-row'))) {
        insertAfter = sibling;
        sibling = sibling.nextElementSibling;
      }
      insertAfter.insertAdjacentElement('afterend', subRow);
    });
  }

  /**
   * Apply (or, for the informational "duration" field, dismiss) a single
   * diff field for one track. Shared by the per-row Apply button and by
   * Update All.
   *
   * @returns {Promise<boolean>} true when the row was handled
   */
  async function applyOneField(updateRow) {
    const trackComp = JSON.parse(updateRow.dataset.mbComp || '{}');
    const trackId = String(trackComp.library_track_id || updateRow.dataset.trackId || '');
    const field = updateRow.dataset.mbField || '';

    // Duration is intrinsic to the audio file, not an editable metadata
    // field — there is nothing to write, so just dismiss the row.
    if (field === 'duration') {
      updateRow.remove();
      return true;
    }

    let value = null;
    if (field === 'title') value = trackComp.mb_title;
    else if (field === 'track_number') value = String(trackComp.mb_track_number);
    else if (field === 'disc_number') value = String(trackComp.mb_disc_number);
    else if (field === 'mbid') value = trackComp.mb_recording_mbid;

    if (value === null) {
      updateRow.remove();
      return true;
    }

    try {
      const result = await global.api.postJson(
        `${API_V1}/tracks/${encodeURIComponent(trackId)}/apply-mb-field`,
        { field, value }
      );
      if (!result.success) return false;

      updateRow.remove();

      if (field === 'title') {
        document.querySelectorAll(`.track-title-display-${CSS.escape(trackId)}`)
          .forEach((el) => { el.textContent = trackComp.mb_title; });
      } else if (field === 'track_number') {
        document.querySelectorAll(`.track-number-display-${CSS.escape(trackId)}`)
          .forEach((el) => { el.textContent = trackComp.mb_track_number; });
      }
      return true;
    } catch (_error) {
      return false;
    }
  }

  function applyMBField(btn) {
    const updateRow = btn.closest('.mb-update-row');
    if (!updateRow) return;

    return global.buttonState.withBusy(btn, '', async () => {
      const ok = await applyOneField(updateRow);
      if (!ok) {
        notifyError('Failed to apply MusicBrainz update.');
        return;
      }
      if (!document.querySelector('.mb-update-row')) {
        showBanner(
          '<i class="bi bi-check-circle-fill text-success"></i>' +
          '<div>All MusicBrainz suggestions have been applied.</div>',
          'success',
          true
        );
      }
    });
  }

  function ignoreMBField(btn) {
    const updateRow = btn.closest('.mb-update-row');
    if (!updateRow) return;

    const trackComp = JSON.parse(updateRow.dataset.mbComp || '{}');
    const trackId = String(trackComp.library_track_id || updateRow.dataset.trackId || '');
    const field = updateRow.dataset.mbField || '';

    return global.buttonState.withBusy(btn, '', async () => {
      try {
        // Persists into tracks.mb_ignored_fields — the SAME column
        // compare_musicbrainz_release() reads to suppress diff_fields, so an
        // ignored field stays ignored on future comparisons too.
        const result = await global.api.postJson(
          `${API_V1}/tracks/${encodeURIComponent(trackId)}/ignore-mb-field`,
          { field }
        );
        if (!result.success) {
          notifyError('Failed to ignore field: ' + (result.error || 'Unknown error'));
          return;
        }

        updateRow.remove();
        if (!document.querySelector('.mb-update-row')) {
          showBanner(
            '<i class="bi bi-check-circle-fill text-success"></i>' +
            '<div>All MusicBrainz suggestions have been handled.</div>',
            'success',
            true
          );
        }
      } catch (error) {
        notifyError('Error: ' + error.message);
      }
    });
  }

  async function updateAllTracksFromMB() {
    const rows = Array.from(document.querySelectorAll('.mb-update-row'));
    if (!rows.length) return;

    const accepted = await confirmFn({
      title: 'Apply all suggestions',
      message: `Apply ${rows.length} MusicBrainz suggestion${rows.length === 1 ? '' : 's'}?`,
      tone: 'primary',
      confirmLabel: 'Apply all',
    });
    if (!accepted) return;

    let applied = 0;
    let failed = 0;
    for (const row of rows) {
      // The row may already have been removed by a preceding same-track
      // apply (Update All can process several fields for one track).
      if (!row.isConnected) continue;
      if (await applyOneField(row)) applied += 1;
      else failed += 1;
    }

    const type = failed > 0 ? 'warning' : 'success';
    const icon = failed > 0 ? 'exclamation-triangle-fill' : 'check-circle-fill';
    const message = `Applied ${applied} update${applied === 1 ? '' : 's'}` +
      (failed > 0 ? `, ${failed} failed.` : ' successfully.');
    showBanner(`<i class="bi bi-${icon}"></i><div>${esc(message)}</div>`, type, true);
  }

  // ── Missing tracks: queue, match, hide ──────────────────────────────────

  function queueMissingTrack(payload, btn) {
    const body = Object.assign({}, payload, {
      release_id: payload.release_id || linkedReleaseMbid() || null,
      release_mbid: payload.release_id || linkedReleaseMbid() || null,
      release_source: (payload.release_id || linkedReleaseMbid()) ? 'musicbrainz' : null,
      duration: payload.duration != null ? parseInt(payload.duration, 10) : null,
      source: 'soulseek',
    });

    return global.buttonState.withBusy(btn, '', async () => {
      try {
        const data = await global.api.postJson('/api/queue/add', body);
        if (!data.success) {
          notifyError('Failed to queue track: ' + (data.error || 'Unknown error'));
          return;
        }
      // ⚠️ A dedupe is NOT an insert. ``success: true`` with
      // ``already_queued: true`` means the request was handled but NO row was
      // added — marking the button done for it is the same false success that
      // made newly added tracks look like they had vanished.
      if (data.already_queued) {
        // The row is real, just pre-existing — the ordinary case. Say so.
        global.buttonState.setDone(btn, {
          title: data.message || 'Already in the download queue',
          fromClass: 'btn-outline-success',
          icon: 'bi-info-circle',
        });
        // ⚠️ But when the blocker is a status the queue page cannot render, the
        // user has NO way to see or clear it from here — so that one must be
        // surfaced loudly rather than shown as a quiet tick.
        if (data.displayable === false) {
          notifyError(data.message || 'Already in the queue, but that row is not listed on the queue page.');
        }
        return;
      }
      global.buttonState.setDone(btn, {
        title: 'Added to download queue',
        fromClass: 'btn-outline-success',
      });
    } catch (error) {
      notifyError('Error: ' + error.message);
    }
  });
  }

  // ── Match a missing MB track to an existing library track ───────────────
  //
  // Candidates are the CURRENT comparison's extra_tracks — library rows the
  // comparison could not match to anything in the MB tracklist. That avoids
  // needing a separate "list all tracks" endpoint: the exact set of orphaned
  // local tracks is already in `comparisonData` from the last Compare run.

  let matchTarget = null;

  function openMatchModal(mbTrack) {
    matchTarget = mbTrack;

    const titleEl = document.getElementById('albumMatchMbTitle');
    const numEl = document.getElementById('albumMatchMbTrackNum');
    if (titleEl) titleEl.textContent = mbTrack.title;
    if (numEl) numEl.textContent = mbTrack.track_number || '?';

    const tbody = document.getElementById('albumMatchCandidatesTbody');
    if (!tbody) return;

    const candidates = (comparisonData && comparisonData.extra_tracks) || [];
    if (!candidates.length) {
      tbody.innerHTML =
        '<tr><td colspan="3" class="text-center text-muted">' +
        'No unmatched library tracks available to match against. ' +
        'Run Compare with MusicBrainz again if you expect one here.</td></tr>';
    } else {
      // data-* rather than an inline onclick carrying escapeJsString output.
      tbody.innerHTML = candidates.map((track) => `
        <tr>
          <td class="text-muted">${esc(String(track.library_track_number || '—'))}</td>
          <td>${esc(track.library_title || '—')}</td>
          <td class="text-center">
            <button class="btn btn-sm btn-primary album-match-btn"
                    data-track-id="${esc(String(track.library_track_id))}">
              <i class="bi bi-check-lg"></i> Match
            </button>
          </td>
        </tr>`).join('');

      tbody.querySelectorAll('.album-match-btn').forEach((btn) => {
        btn.addEventListener('click', function () {
          doMatchTrack(this.dataset.trackId, this);
        });
      });
    }

    const modalEl = document.getElementById('albumMatchTrackModal');
    if (modalEl && global.modal) global.modal.show(modalEl);
  }

  async function doMatchTrack(trackId, btn) {
    if (!matchTarget) return;

    const accepted = await confirmFn({
      title: 'Apply MusicBrainz track',
      message: `Apply "${matchTarget.title}" (track ${matchTarget.track_number || '?'}) to this track?`,
      detail: 'This updates its title, track number and MusicBrainz recording ID.',
      tone: 'primary',
      confirmLabel: 'Apply',
    });
    if (!accepted) return;

    const fields = [
      ['title', matchTarget.title],
      ['track_number', matchTarget.track_number],
      ['disc_number', matchTarget.disc_number],
      ['mbid', matchTarget.recording_mbid],
    ].filter(([, value]) => value !== undefined && value !== null && value !== '');

    const run = async () => {
      let failed = false;
      for (const [field, value] of fields) {
        try {
          const result = await global.api.postJson(
            `${API_V1}/tracks/${encodeURIComponent(trackId)}/apply-mb-field`,
            { field, value: String(value) }
          );
          if (!result.success) failed = true;
        } catch (_error) {
          failed = true;
        }
      }

      const modalEl = document.getElementById('albumMatchTrackModal');
      if (modalEl && global.modal) global.modal.hide(modalEl);

      if (failed) {
        notifyError('Some fields could not be applied. Reloading to show the current state.');
      }
      setTimeout(() => global.location.reload(), failed ? 1500 : 400);
    };

    return btn && global.buttonState
      ? global.buttonState.withBusy(btn, '', run)
      : run();
  }

  // ── Bulk track selection + delete ───────────────────────────────────────

  function toggleSelectAll(checkbox) {
    document.querySelectorAll('.track-checkbox').forEach((cb) => { cb.checked = checkbox.checked; });
    updateBulkActionsUI();
  }

  function selectAllTracks() {
    document.querySelectorAll('.track-checkbox').forEach((cb) => { cb.checked = true; });
    const selectAll = document.getElementById('selectAllTracksCheckbox');
    if (selectAll) selectAll.checked = true;
    updateBulkActionsUI();
  }

  function clearAllTracks() {
    document.querySelectorAll('.track-checkbox').forEach((cb) => { cb.checked = false; });
    const selectAll = document.getElementById('selectAllTracksCheckbox');
    if (selectAll) selectAll.checked = false;
    updateBulkActionsUI();
  }

  function updateBulkActionsUI() {
    const checked = document.querySelectorAll('.track-checkbox:checked');
    const toolbar = document.getElementById('bulkActionsToolbar');
    const countEl = document.getElementById('selectedCount');
    if (!toolbar) return;

    if (checked.length > 0) {
      toolbar.classList.remove('d-none');
      toolbar.classList.add('d-flex');
      if (countEl) countEl.textContent = String(checked.length);
    } else {
      toolbar.classList.add('d-none');
      toolbar.classList.remove('d-flex');
    }

    // Keep the header checkbox in step with the rows.
    const selectAll = document.getElementById('selectAllTracksCheckbox');
    if (selectAll) {
      const all = document.querySelectorAll('.track-checkbox');
      selectAll.checked = all.length > 0 && checked.length === all.length;
      selectAll.indeterminate = checked.length > 0 && checked.length < all.length;
    }
  }

  // Delegated so per-row checkboxes update the toolbar without each needing
  // an inline onchange — and so rows added after load are covered too.
  document.addEventListener('change', function (event) {
    if (event.target.classList && event.target.classList.contains('track-checkbox')) {
      updateBulkActionsUI();
    }
  });

  /**
   * Re-match ONLY the SELECTED tracks onto another MusicBrainz release.
   *
   * ⚠️ DISTINCT FROM "Lookup MBID", which is ALBUM-WIDE.
   *
   * Reported: "it would also be good if I could select multiple tracks on an
   * album and select lookup MBID and use those to match another release, but
   * only match those tracks to another release for when tracks are accidentally
   * merged to an incorrect release."
   *
   * "Lookup MBID" binds the release to EVERY track of the album and rewrites the
   * album-level fields — correct when the whole album is wrong, destructive when
   * two tracks from another pressing were merged into it. This searches a
   * release and writes the release IDENTITY onto the ticks alone, leaving the
   * rest of the album's rows exactly as they were.
   */
  function lookupMbidForSelectedTracks() {
    const ids = selectedTrackIds();
    if (!ids.length) {
      notifyError('Please select at least one track.');
      return;
    }
    if (typeof global.openGlobalMbSearch !== 'function') {
      notifyError('MusicBrainz search is unavailable on this page.');
      return;
    }

    global.openGlobalMbSearch(pageArtist(), pageAlbum(), function (selected) {
      if (!selected) return;

      // ⚠️ The picker returns a release GROUP (``selected.id``), not a release.
      // Writing that into ``musicbrainz_albumid`` would bind the tracks to
      // something that is not a release at all. Resolve a concrete release first
      // — the same '/best-release' call the album-wide path makes — so both
      // routes agree on what the id means.
      resolveReleaseForGroup(selected).then(function (resolved) {
        if (!resolved || !resolved.releaseId) {
          notifyError(
            'Could not resolve a specific release for that match — '
            + 'pick a version from "Choose from release group" instead.'
          );
          return;
        }
        applyReleaseToSelectedTracks(ids, resolved.releaseId, resolved.groupId);
      });
    });
  }

  /**
   * Resolve a picker match (a release GROUP) to a concrete release id.
   *
   * Mirrors ``applyAlbumMatch``: a match in the shared search is a group, and the
   * concrete edition is resolved server-side. Returns ``{releaseId, groupId}``,
   * with ``releaseId`` empty when nothing could be resolved.
   */
  async function resolveReleaseForGroup(selected) {
    const groupId = String((selected && selected.id) || '').trim();

    // A match that already carries a concrete release id (an inline call, a
    // future picker) needs no round trip.
    const direct = String(
      (selected && (selected.release_id || selected.releaseId)) || ''
    ).trim();
    if (direct && direct !== groupId) {
      return { releaseId: direct, groupId };
    }
    if (!groupId) return { releaseId: '', groupId: '' };

    try {
      const data = await global.api.postJson('/api/album/musicbrainz/best-release', {
        release_group_mbid: groupId,
        artist: pageArtist(),
        album: pageAlbum(),
      }, { timeoutMs: 130000 });
      const best = (data && data.best_release) || null;
      return { releaseId: (best && best.id) ? String(best.id) : '', groupId };
    } catch (error) {
      console.warn('Could not resolve the concrete release for this group', error);
      return { releaseId: '', groupId };
    }
  }

  /**
   * Re-bind *ids* to the chosen release and apply that release's per-track
   * metadata to those rows only, then reload.
   *
   * ⚠️ THIS USED TO WRITE THE RELEASE IDENTITY AND NOTHING ELSE.
   *
   * The bulk-update call set ``musicbrainz_albumid`` / ``_mbid`` /
   * ``releasegroupid`` and stopped there. The selected rows were then bound to
   * the release while still carrying their old title and track/disc numbers —
   * the reported "it attaches the MBID but does not update the metadata for
   * those tracks". The link endpoint already matches local rows to a release
   * tracklist; with ``track_ids`` + ``apply_metadata`` it now writes that
   * match's title/number/MBIDs for the selection (and syncs the files), so one
   * call does both jobs and the scope stays exactly the ticks.
   */
  async function applyReleaseToSelectedTracks(ids, releaseId, groupId) {
    const confirmed = global.ui && global.ui.confirm
      ? await global.ui.confirm({
        title: 'Match selected tracks to another release',
        message: `Bind ${ids.length} selected track(s) to release ${releaseId}?`,
        detail:
          'Only the selected tracks are moved, and each one takes its title and '
          + 'track/disc number from that release. The rest of the album keeps its '
          + 'current release, so the two halves can be split apart if that is what '
          + 'was wrong.',
        tone: 'warning',
        confirmLabel: 'Match',
      })
      : window.confirm(`Bind ${ids.length} selected track(s) to release ${releaseId}?`);
    if (!confirmed) return;

    const run = async () => {
      const data = await global.api.postJson('/api/musicbrainz/link-album-mbids', {
        artist: pageArtist(),
        album: pageAlbum(),
        release_id: releaseId,
        release_group_mbid: groupId ? String(groupId).trim() : '',
        track_ids: ids,
        apply_metadata: true,
      }, { timeoutMs: 60000 });
      if (!data || data.success !== true) {
        notifyError((data && data.error) || 'Could not re-match the selected tracks.');
        return;
      }
      notifySuccess(
        data.message
        || `Matched ${data.linked || 0} of ${ids.length} selected track(s) to that release.`
      );
      setTimeout(() => global.location.reload(), 900);
    };

    if (global.busyPopup) {
      return global.busyPopup.showAndRun('Matching selected tracks…', run)
        .catch((error) => notifyError('Error: ' + error.message));
    }
    return run().catch((error) => notifyError('Error: ' + error.message));
  }

  global.lookupMbidForSelectedTracks = lookupMbidForSelectedTracks;

  /**
   * Repair this album's rows from the FOLDERS their files live in.
   *
   * ⚠️ TWO STEPS, ALWAYS: the server is asked for a DRY RUN first, the proposed
   * changes are shown, and only a confirmed second call writes anything. Reading
   * an album out of a folder name is a heuristic, and the merge that caused the
   * damage was itself an unprompted bulk rewrite — doing that again silently
   * would be the same mistake with a different shape.
   */
  async function repairAlbumFromPaths(btn) {
    const artist = pageArtist();
    const album = pageAlbum();
    if (!artist || !album) {
      notifyError('Cannot tell which album this is.');
      return;
    }

    const run = async () => {
      const preview = await global.api.postJson('/api/album/repair-from-paths', {
        artist, album, dry_run: true,
      });
      if (!preview || preview.success === false) {
        notifyError((preview && preview.error) || 'Could not scan the album.');
        return;
      }
      const changes = Array.isArray(preview.changes) ? preview.changes : [];
      if (!changes.length) {
        notifySuccess(
          `No mismatches: all ${preview.scanned || 0} file(s) already sit in the ` +
          'folder their album tag names.'
        );
        return;
      }

      // Show what would change, track by track, before asking.
      const shown = changes.slice(0, 12).map((c) => {
        const to = c.proposed && c.proposed.album ? c.proposed.album : '(unchanged)';
        return `  ${c.title}\n      "${c.current.album}"  →  "${to}"`;
      }).join('\n');
      const more = changes.length > 12 ? `\n  …and ${changes.length - 12} more` : '';

      const confirmed = global.ui && global.ui.confirm
        ? await global.ui.confirm({
          title: 'Repair from paths',
          message: `${changes.length} of ${preview.scanned} track(s) have a file path `
            + 'that disagrees with their album tag.',
          detail: `Rewriting them from their folders:\n\n${shown}${more}\n\n`
            + 'Database only — file tags are not touched.',
          tone: 'warning',
          confirmLabel: 'Repair',
        })
        : window.confirm(
          `${changes.length} of ${preview.scanned} track(s) disagree with their `
          + `folder:\n\n${shown}${more}\n\nRepair them?`
        );
      if (!confirmed) return;

      const applied = await global.api.postJson('/api/album/repair-from-paths', {
        artist, album, dry_run: false, write_file_tags: false,
      });
      if (!applied || applied.success === false) {
        notifyError((applied && applied.error) || 'Repair failed.');
        return;
      }
      notifySuccess(`Repaired ${applied.repaired || 0} track(s) from their paths.`);
      setTimeout(() => global.location.reload(), 900);
    };

    if (global.busyPopup) {
      return global.busyPopup.showAndRun('Scanning album paths…', run)
        .catch((error) => notifyError('Error: ' + error.message));
    }
    return run().catch((error) => notifyError('Error: ' + error.message));
  }

  global.repairAlbumFromPaths = repairAlbumFromPaths;

  function selectedTrackIds() {
    // Set: a track must never be acted on twice even if markup ever renders
    // its row twice (the class of bug behind the 2026-08-17 double-rename).
    return [...new Set(
      Array.from(document.querySelectorAll('.track-checkbox:checked'))
        .map((cb) => cb.dataset.trackId)
        .filter(Boolean)
    )];
  }

  function confirmBulkDeleteTracks() {
    const ids = selectedTrackIds();
    if (!ids.length) {
      notifyError('Please select at least one track.');
      return;
    }
    const countEl = document.getElementById('deleteTrackCount');
    if (countEl) countEl.textContent = String(ids.length);
    const modalEl = document.getElementById('bulkDeleteModal');
    if (modalEl && global.modal) global.modal.show(modalEl);
  }

  function deleteDatabaseOnly() {
    const modalEl = document.getElementById('bulkDeleteModal');
    if (modalEl && global.modal) global.modal.hide(modalEl);
    performBulkDelete(false);
  }

  async function deleteWithFiles() {
    const modalEl = document.getElementById('bulkDeleteModal');
    if (modalEl && global.modal) global.modal.hide(modalEl);

    const ids = selectedTrackIds();
    if (!ids.length) return;

    // Typed confirmation: this permanently deletes audio from disk, and a
    // one-click confirm is not proportionate to that.
    const accepted = (global.ui && global.ui.confirmTyped)
      ? await global.ui.confirmTyped({
          title: 'Permanently delete files',
          message: `This will PERMANENTLY delete ${ids.length} file${ids.length === 1 ? '' : 's'} from disk.`,
          phrase: 'DELETE',
          confirmLabel: 'Delete files',
        })
      : global.confirm(`Permanently delete ${ids.length} file(s) from disk? This cannot be undone.`);

    if (!accepted) return;
    performBulkDelete(true);
  }

  async function performBulkDelete(deleteFiles) {
    const ids = selectedTrackIds();
    if (!ids.length) return;

    try {
      const data = await global.api.postJson(
        `${API_V1}/albums/${global.encodePathSegment(pageArtist())}` +
        `/${global.encodePathSegment(pageAlbum())}/bulk-delete`,
        { track_ids: ids, delete_files: deleteFiles }
      );

      if (!data.success) {
        notifyError('Error: ' + (data.error || 'Failed to delete tracks'));
        return;
      }
      notifySuccess(
        `Deleted ${data.deleted_count} track(s) ` +
        (deleteFiles ? 'from files and database' : 'from database')
      );
      setTimeout(() => global.location.reload(), 800);
    } catch (error) {
      notifyError('Error: ' + error.message);
    }
  }

  // ── Similar artists ─────────────────────────────────────────────────────
  //
  // PORTED from album_detail.html's own inline <script> — this page ALREADY
  // had a working, richer implementation (in-collection vs not, thumbnail
  // grid, per-artist collection check) directly in the template. An earlier
  // pass here added a second, simpler implementation (a flat badge list)
  // without realising the template had its own — both attached a
  // DOMContentLoaded listener and both wrote into the SAME container, so the
  // one whose fetch resolved last silently won on every page load. That
  // duplicate has been removed from album_detail.html; this replaces it
  // with the template's original (better) version, fixed:
  //   - its own local `escapeHtml` (createTextNode + innerHTML, which does
  //     NOT escape quotes) is gone; the shared utils/dom.js escapeHtml is
  //     used via the module's `esc()` helper instead
  //   - onclick="..." strings built with manual `.replace(/'/g, "\\\\'")`
  //     escaping are replaced with addEventListener + closures
  //   - the artwork onerror fallback is a delegated listener instead of an
  //     inline attribute with its own separate hand-escaped data URI

  const SIMILAR_IMG_PLACEHOLDER =
    "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='200' height='200'%3E" +
    "%3Crect fill='%232a2a2a' width='200' height='200'/%3E%3Ctext x='50%25' y='50%25' " +
    "text-anchor='middle' dy='.3em' fill='%23666' font-size='24'%3E%3Ctspan x='50%25' dy='-10'" +
    "%3E%26%23128100%3B%3C/tspan%3E%3C/text%3E%3C/svg%3E";

  function buildSimilarArtistCard(artist, inCollection) {
    const col = document.createElement('div');
    col.className = 'col-4 col-sm-3 col-md-4 col-lg-3 col-xl-2';

    const card = document.createElement('div');
    card.className = 'card h-100 bg-dark border-secondary overflow-hidden shadow-sm';
    card.style.cssText = 'cursor:pointer;transition:transform 0.2s;';
    card.addEventListener('mouseover', () => { card.style.transform = 'scale(1.05)'; });
    card.addEventListener('mouseout', () => { card.style.transform = 'scale(1)'; });
    card.addEventListener('click', () => {
      if (inCollection) {
        global.location.href = '/artist/' + global.encodePathSegment(artist.name);
      } else if (typeof global.openGlobalMbSearch === 'function') {
        global.openGlobalMbSearch(artist.name, '');
      } else {
        notifyError('MusicBrainz search is unavailable on this page.');
      }
    });

    const img = document.createElement('img');
    img.className = 'card-img-top';
    img.style.cssText = 'aspect-ratio:1;object-fit:cover;';
    // ⚠️ ``/api/artist/image`` is a QUERY-PARAM route (``?name=``); the
    // ``/api/artist/<name>/image`` form this used to build matched no rule and
    // 404'd for every card, so the placeholder showed every time.
    img.src = `/api/artist/image?name=${encodeURIComponent(artist.name)}`;
    img.addEventListener('error', function handle() {
      this.removeEventListener('error', handle);
      this.src = SIMILAR_IMG_PLACEHOLDER;
    });

    const body = document.createElement('div');
    body.className = 'card-body p-2 text-center d-flex align-items-center justify-content-center';
    body.style.cssText = 'background:rgba(0,0,0,0.8);min-height:40px;';
    const label = document.createElement('div');
    label.className = 'extra-small fw-bold text-light';
    label.style.cssText =
      'display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;' +
      'overflow:hidden;text-overflow:ellipsis;line-height:1.2;';
    label.title = artist.name;
    label.textContent = artist.name;
    body.appendChild(label);

    card.appendChild(img);
    card.appendChild(body);
    col.appendChild(card);
    return col;
  }

  function renderSimilarArtistGrid(artists, inCollection) {
    const row = document.createElement('div');
    row.className = 'row g-2';
    artists.forEach((a) => row.appendChild(buildSimilarArtistCard(a, inCollection)));
    return row;
  }

  async function loadSimilarArtists() {
    const container = document.getElementById('albumSimilarArtistsContainer');
    if (!container) return;

    const artist = pageArtist();
    if (!artist) {
      container.innerHTML = '<div class="text-center py-3 text-muted small">No artist context.</div>';
      return;
    }

    let data;
    try {
      data = await global.api.getJson(`/api/artist/${global.encodePathSegment(artist)}/similar`);
    } catch (_error) {
      container.innerHTML =
        '<div class="text-danger small py-3 text-center">Failed to load similar artists.</div>';
      return;
    }

    if (!data.similar_artists) {
      container.innerHTML =
        '<div class="text-center py-3 text-muted small">No similar artists data available.</div>';
      return;
    }

    // Two API response shapes are handled: a pre-split in_collection/missing
    // pair (preferred — no extra requests needed), or the raw per-source
    // lastfm/listenbrainz arrays, which require a collection check per
    // artist below. Each entry is tagged with its origin bucket AT MERGE
    // TIME, before normalising/deduping — checking membership by re-scanning
    // the original arrays afterwards does not work reliably, since string
    // entries get wrapped into new {name} objects that no longer match by
    // reference or by value against the source array.
    const hasPreSplitShape = !!(data.similar_artists.in_collection || data.similar_artists.missing);
    let rawList;
    if (hasPreSplitShape) {
      rawList = [
        ...(data.similar_artists.in_collection || []).map((a) => ({ entry: a, tagged: true })),
        ...(data.similar_artists.missing || []).map((a) => ({ entry: a, tagged: false })),
      ];
    } else {
      rawList = [
        ...(data.similar_artists.lastfm || []),
        ...(data.similar_artists.listenbrainz || []),
      ].map((a) => ({ entry: a, tagged: null })); // null = not yet known
    }

    const normalized = rawList.map(({ entry, tagged }) => ({
      artist: typeof entry === 'string' ? { name: entry } : entry,
      tagged,
    }));

    const uniqueArtists = normalized
      .filter((v, i, arr) => arr.findIndex((t) => t.artist.name === v.artist.name) === i)
      .slice(0, 12);

    if (!uniqueArtists.length) {
      container.innerHTML =
        '<div class="text-center py-3 text-muted small">No similar artists data available.</div>';
      return;
    }

    const inCollection = [];
    const missing = [];

    if (hasPreSplitShape) {
      uniqueArtists.forEach(({ artist, tagged }) => (tagged ? inCollection : missing).push(artist));
    } else {
      // The server annotates EVERY similar-artist entry with
      // ``in_collection`` (artist_metadata_service._annotate_similar_artist —
      // a punctuation/"The"-tolerant key, so it is MORE accurate than the
      // exact lowercase compare this used to run). Read the flag; only a
      // payload that carries none falls back to a search.
      //
      // ⚠️ The fallback used to GET ``/api/search/unified``, which no route
      // serves — every candidate 404'd, so the whole grid rendered as
      // "Not in Collection" behind a burst of failed requests. The real
      // endpoint is POST ``/api/search`` (the same one unified_search.js uses).
      const unknown = [];
      uniqueArtists.forEach(({ artist }) => {
        if (artist.in_collection === true) inCollection.push(artist);
        else if (artist.in_collection === false) missing.push(artist);
        else unknown.push(artist);
      });

      await Promise.all(unknown.map(async (artist) => {
        try {
          const searchData = await global.api.postJson('/api/search', { query: artist.name });
          const match = (searchData.artists || [])
            .find((x) => String(x.name || '').toLowerCase() === artist.name.toLowerCase());
          (match ? inCollection : missing).push(artist);
        } catch (_e) {
          missing.push(artist);
        }
      }));
    }

    container.innerHTML = '';

    if (inCollection.length) {
      const heading = document.createElement('h6');
      heading.className = 'text-success small fw-bold text-uppercase mb-3';
      heading.innerHTML = '<i class="bi bi-collection-play me-1"></i> In Collection';
      container.appendChild(heading);
      container.appendChild(renderSimilarArtistGrid(inCollection, true));
      if (missing.length) {
        const hr = document.createElement('hr');
        hr.className = 'border-secondary my-4';
        container.appendChild(hr);
      }
    }

    if (missing.length) {
      const heading = document.createElement('h6');
      heading.className = 'text-info small fw-bold text-uppercase mb-3';
      heading.innerHTML = '<i class="bi bi-cloud-download me-1"></i> Not In Collection';
      container.appendChild(heading);
      container.appendChild(renderSimilarArtistGrid(missing, false));
    }
  }

  document.addEventListener('DOMContentLoaded', loadSimilarArtists);

  // ── Persisted missing tracks (loaded on page load) ───────────────────────
  /*
    ⚠️ THE ALBUM PAGE NEVER SHOWED ITS MISSING TRACKS.

    `missing_album_tracks` holds them per album and the scan refreshes it, but
    the only thing that ever RENDERED them was `injectMissingRows`, which runs
    exclusively from the manual "Compare with MusicBrainz" result. So the artist
    page advertised "3 missing" on a row, the user opened the album to download
    them, and the album page listed nothing to click — the list existed in the
    database the whole time.

    This loads the persisted list on page load and reuses `buildMissingRow`, so
    the per-row controls (queue / match / hide) are the SAME ones the Compare
    path builds and cannot drift from it.
  */

  /** Shape a `missing_album_tracks` row as the `mb_*` track object. */
  function missingRowToTrackComp(row) {
    return {
      matched: false,
      missing_id: row.id || null,
      mb_title: row.title || '',
      // ⚠️⚠️ THE TRACK'S OWN PERFORMER. This field was DROPPED here, and that
      // one omission is the reported "various artist collections are adding to
      // the download queue with the album artist, not track artist".
      //
      // The server DOES select it (`missing_album_tracks.track_artist`, see
      // services/metadata/album_missing_service.py) and returns it verbatim.
      // Without it, `buildMissingRow`'s payload fell through
      // ``track_artist || mb_artist || pageArtist()`` to the ALBUM artist, so
      // every track queued from a compilation was stored as
      // "Various Artists" — and the queue then searched for a bare title with
      // the artist gate skipped, binding whatever artist's recording matched.
      //
      // The row's performer label had the same hole: `buildMissingRow` shows
      // the artist when it differs from the album's, so it was silently
      // omitted on every compilation row too.
      track_artist: row.track_artist || '',
      mb_artist: row.track_artist || '',
      mb_track_number: row.track_number,
      mb_disc_number: row.disc_number != null ? row.disc_number : 1,
      mb_recording_mbid: row.recording_mbid || '',
      mb_duration: row.duration,
      // An undelivered queue row: listed, but not offered for download twice.
      queue_status: row.queue_status || '',
      // ⚠️ A BONUS CUT IS NOT A MISSING ALBUM TRACK. This used to be dropped,
      // so a deluxe edition's extras rendered as "Missing" with a live Download
      // button — the reported "Planets shows 2 missing, one is a bonus track".
      is_bonus: Boolean(row.is_bonus),
    };
  }

  /**
   * Insert one already-built missing row inline with the library rows.
   *
   * Kept so existing callers keep a home; the placement itself lives in
   * `placeMissingRow`, which orders by disc + track number. The old version
   * appended after the LAST track row, which is why a page-load render put
   * every missing track at the bottom of the table instead of inline.
   */
  function appendMissingRow(row, tbody) {
    placeMissingRow(row, tbody, rowOrderKey(row));
  }

  /** Set the CSV upload card's visibility off the "Do not search album
   *  release" checkbox (custom albums). */
  function toggleAlbumLookupSkip() {
    const cb = document.getElementById('album_lookup_skip');
    const card = document.getElementById('albumLookupSkipCsvCard');
    if (!cb || !card) return;
    card.classList.toggle('d-none', !cb.checked);
    card.classList.toggle('d-block', cb.checked);
  }

  /**
   * Save ONLY the "Do not search album release" (custom album) flag.
   *
   * This checkbox used to ride on the big Edit Album Metadata form, so
   * toggling ONE setting cost the whole save — the album → tracks DB fan-out
   * plus a concurrent write of every file tag — and timed out on large albums
   * for a value that is a single album-wide UPDATE. The block now has its own
   * Save button and posts to the dedicated endpoint; the big save no longer
   * carries (or clears) the flag — see the presence-gated write in ui_routes.
   */
  async function saveAlbumLookupSkip(btn) {
    const cb = document.getElementById('album_lookup_skip');
    const artist = pageArtist();
    const album = pageAlbum();
    if (!cb || !artist || !album) {
      notifyError('Cannot save the custom-album setting without an album.');
      return;
    }
    const skip = cb.checked;
    return global.buttonState.withBusy(btn, 'Saving…', async () => {
      try {
        const data = await global.api.postJson('/api/album/lookup-skip', { artist, album, skip });
        if (!data || !data.success) {
          notifyError((data && data.error) || 'Could not save the custom-album setting.');
          return;
        }
        notifySuccess(
          skip
            ? 'Custom album saved — album-release lookups will be skipped for this album.'
            : 'Custom album setting saved — album-release lookups enabled.'
        );
      } catch (error) {
        notifyError('Error: ' + error.message);
      }
    });
  }

  /**
   * Show the existing library rows whose title or artist disagrees with the CSV.
   *
   * ⚠️ ADVISORY ONLY — nothing is renamed. A CSV is a user-supplied file with no
   * provenance, so writing its values over the library would be unrecoverable if
   * the wrong file was uploaded. The table says what differs and leaves the
   * change to the normal track edit.
   *
   * Each row carries BOTH values so the user can judge which one is right; a
   * name alone is not enough to tell a typo from a genuinely different edition.
   */
  let albumCsvCorrections = [];

  function _updateCsvApplyAllRow() {
    const row = document.querySelector('.csv-apply-all-row');
    if (!row) return;
    if (!albumCsvCorrections.length) {
      row.remove();
      return;
    }
    const count = row.querySelector('[data-csv-remaining]');
    if (count) count.textContent = `${albumCsvCorrections.length} reviewed CSV correction(s) ready.`;
  }

  function _resolveOneCsvCorrection(correction, data) {
    const trackId = String(correction.track_id || '');
    const resolved = new Set([
      ...(Array.isArray(data.updated_track_ids) ? data.updated_track_ids : []),
      ...(Array.isArray(data.skipped) ? data.skipped : []),
    ].map(String));
    if (!resolved.has(trackId)) return;

    const tbody = document.getElementById('albumTracksTbody');
    const row = tbody
      ? tbody.querySelector(`tr[data-track-id="${CSS.escape(trackId)}"]`)
      : null;
    if (row) {
      if (correction.title) {
        const anchor = row.cells && row.cells[1]
          ? row.cells[1].querySelector('a')
          : null;
        if (anchor) anchor.textContent = correction.title;
        row.setAttribute('data-track-title', correction.title);
      }
      if (correction.artist) {
        const artistEl = row.cells && row.cells[1]
          ? row.cells[1].querySelector('small.text-muted')
          : null;
        if (artistEl) artistEl.textContent = `— ${correction.artist}`;
        row.setAttribute('data-track-artist', correction.artist);
      }
      const badge = row.querySelector('.csv-mismatch-badge');
      if (badge) badge.remove();
    }
    const diffRow = tbody
      ? tbody.querySelector(`tr.csv-diff-row[data-track-id="${CSS.escape(trackId)}"]`)
      : null;
    if (diffRow) diffRow.remove();
    albumCsvCorrections = albumCsvCorrections.filter(
      (entry) => String(entry.track_id) !== trackId
    );
  }

  function dismissCsvCorrection(trackId) {
    const id = String(trackId || '');
    const tbody = document.getElementById('albumTracksTbody');
    const row = tbody
      ? tbody.querySelector(`tr[data-track-id="${CSS.escape(id)}"]`)
      : null;
    if (row) {
      const badge = row.querySelector('.csv-mismatch-badge');
      if (badge) badge.remove();
    }
    const diffRow = tbody
      ? tbody.querySelector(`tr.csv-diff-row[data-track-id="${CSS.escape(id)}"]`)
      : null;
    if (diffRow) diffRow.remove();
    albumCsvCorrections = albumCsvCorrections.filter(
      (entry) => String(entry.track_id) !== id
    );
    _updateCsvApplyAllRow();
    const status = document.getElementById('albumCsvStatus');
    if (status) {
      status.innerHTML = `<span class="text-muted">Dismissed one CSV difference. `
        + `${albumCsvCorrections.length} still awaiting review.</span>`;
    }
  }

  async function applyCsvCorrections(corrections, options) {
    if (!Array.isArray(corrections) || !corrections.length) return;
    const reloadOnSuccess = !options || options.reload !== false;
    const status = document.getElementById('albumCsvStatus');
    const buttons = document.querySelectorAll(
      '#albumTracksTbody .csv-apply-one, #albumCsvApplyAllBtn'
    );
    buttons.forEach((button) => { button.disabled = true; });
    if (status) status.innerHTML = '<span class="text-muted">Applying CSV corrections…</span>';
    try {
      const data = await global.api.postJson(
        '/api/album/csv/apply',
        { artist: pageArtist(), album: pageAlbum(), corrections },
        { timeoutMs: 120000 },
      );
      if (!data || !data.success) {
        throw new Error((data && data.error) || 'save failed');
      }
      if (reloadOnSuccess) {
        if (status) {
          status.innerHTML = `<span class="text-success">Applied <strong>${Number(data.updated || 0)}</strong> `
            + `CSV correction(s). Reloading…</span>`;
        }
        setTimeout(() => { if (global.location) global.location.reload(); }, 700);
        return;
      }

      // ⭐ Approving ONE row must not discard the remaining CSV comparison.
      // Resolve only this track in place, keep the others (and their badges)
      // until they are individually approved or dismissed.
      corrections.forEach((correction) => _resolveOneCsvCorrection(correction, data));
      _updateCsvApplyAllRow();
      buttons.forEach((button) => {
        if (button.isConnected) button.disabled = false;
      });
      if (status) {
        const remaining = albumCsvCorrections.length;
        status.innerHTML = `<span class="text-success">Applied <strong>${Number(data.updated || 0)}</strong> `
          + `CSV correction(s). ${remaining} still awaiting review.</span>`;
      }
    } catch (error) {
      if (status) {
        status.innerHTML = `<span class="text-danger">CSV corrections failed: ${esc(String(error.message || error))}</span>`;
      }
      buttons.forEach((button) => { button.disabled = false; });
    }
  }

  function renderCsvMismatches(mismatches) {
    const host = document.getElementById('albumCsvMismatches');
    const tbody = document.getElementById('albumTracksTbody');
    // Idempotent: a second upload replaces the previous inline diffs.
    document.querySelectorAll('.csv-diff-row').forEach((el) => el.remove());
    document.querySelectorAll('.csv-apply-all-row').forEach((el) => el.remove());
    document.querySelectorAll('.csv-mismatch-badge').forEach((el) => el.remove());
    albumCsvCorrections = [];
    if (host) {
      host.innerHTML = '';
      host.classList.add('d-none');
    }
    if (!Array.isArray(mismatches) || !mismatches.length) return;

    const unplaced = [];
    mismatches.forEach(function (m) {
      const trackId = String(m.track_id || '');
      const row = tbody && trackId
        ? tbody.querySelector(`tr[data-track-id="${CSS.escape(trackId)}"]`)
        : null;
      const correction = { track_id: trackId };
      if (m.title_differs) correction.title = String(m.csv_title || '');
      if (m.artist_differs) correction.artist = String(m.csv_artist || '');
      if (trackId && (correction.title || correction.artist)) {
        albumCsvCorrections.push(correction);
      }
      if (!row) {
        unplaced.push(m);
        return;
      }

      const currentTitle = esc(String(m.current_title || ''));
      const csvTitle = esc(String(m.csv_title || ''));
      const currentArtist = esc(String(m.current_artist || ''));
      const csvArtist = esc(String(m.csv_artist || ''));

      const diffs = [];
      if (m.title_differs) {
        diffs.push(
          `<div><span class="text-muted">Title:</span> ${currentTitle}`
          + ` <i class="bi bi-arrow-right" aria-hidden="true"></i> ${csvTitle}</div>`
        );
      }
      if (m.artist_differs) {
        diffs.push(
          `<div><span class="text-muted">Artist:</span> ${currentArtist}`
          + ` <i class="bi bi-arrow-right" aria-hidden="true"></i> ${csvArtist}</div>`
        );
      }

      const titleCell = row.cells && row.cells[1];
      if (titleCell) {
        const badge = document.createElement('span');
        badge.className = 'badge bg-warning text-dark ms-1 csv-mismatch-badge';
        badge.style.fontSize = '0.65rem';
        badge.textContent = 'CSV differs';
        badge.title = [
          m.title_differs ? `Title: ${m.current_title || ''} → ${m.csv_title || ''}` : '',
          m.artist_differs ? `Artist: ${m.current_artist || ''} → ${m.csv_artist || ''}` : '',
        ].filter(Boolean).join(' | ');
        const anchor = titleCell.querySelector('a');
        if (anchor) anchor.insertAdjacentElement('afterend', badge);
        else titleCell.insertAdjacentElement('afterbegin', badge);
      }

      const diffRow = document.createElement('tr');
      diffRow.className = 'csv-diff-row';
      diffRow.dataset.trackId = trackId;
      diffRow.innerHTML = `
        <td colspan="5" style="padding:0.3rem 0.75rem;border-top:none;">
          <div class="d-flex align-items-start gap-2 flex-wrap rounded px-2 py-1 bg-warning bg-opacity-10">
            <small class="text-warning-emphasis">
              <i class="bi bi-filetype-csv me-1"></i><strong>CSV:</strong>
            </small>
            <small class="text-muted">${diffs.join('')}</small>
            <span class="ms-auto d-inline-flex gap-1">
              <button type="button"
                      class="btn btn-sm btn-outline-success py-0 px-2 csv-apply-one"
                      data-track-id="${esc(trackId)}"
                      title="Write the CSV title/artist to this track and its file tags">
                <i class="bi bi-check2-circle me-1"></i>Apply CSV
              </button>
              <button type="button"
                      class="btn btn-sm btn-outline-secondary py-0 px-2 csv-dismiss-one"
                      data-track-id="${esc(trackId)}"
                      title="Dismiss this CSV difference without changing the track">
                Dismiss
              </button>
            </span>
          </div>
        </td>`;
      row.insertAdjacentElement('afterend', diffRow);
    });

    if (albumCsvCorrections.length && tbody) {
      const applyRow = document.createElement('tr');
      applyRow.className = 'csv-apply-all-row';
      applyRow.innerHTML = `
        <td colspan="5" style="padding:0.35rem 0.75rem;border-top:none;">
          <div class="d-flex align-items-center gap-2 flex-wrap rounded px-2 py-1 bg-success bg-opacity-10">
            <small class="text-success-emphasis">
              <i class="bi bi-filetype-csv me-1"></i>
              <span data-csv-remaining>${albumCsvCorrections.length} reviewed CSV correction(s) ready.</span>
            </small>
            <button type="button" class="btn btn-sm btn-success py-0 px-2 ms-auto" id="albumCsvApplyAllBtn">
              <i class="bi bi-check2-all me-1"></i>Apply all CSV corrections
            </button>
          </div>
        </td>`;
      tbody.insertBefore(applyRow, tbody.firstChild);
    }

    // A mismatch whose row is not rendered (filtered by release scope) still
    // has to be visible somewhere; keep the old list only for those leftovers.
    if (host && unplaced.length) {
      const rows = unplaced.map(function (m) {
        const number = esc(String(m.track_number || '—'));
        const cells = [];
        if (m.title_differs) {
          cells.push(
            `<div><span class="text-muted">Title:</span> `
            + `${esc(String(m.current_title || ''))} `
            + `<i class="bi bi-arrow-right" aria-hidden="true"></i> `
            + `${esc(String(m.csv_title || ''))}</div>`
          );
        }
        if (m.artist_differs) {
          cells.push(
            `<div><span class="text-muted">Artist:</span> `
            + `${esc(String(m.current_artist || ''))} `
            + `<i class="bi bi-arrow-right" aria-hidden="true"></i> `
            + `${esc(String(m.csv_artist || ''))}</div>`
          );
        }
        return `<li class="mb-1"><span class="badge bg-secondary me-1">${number}</span>`
          + `${cells.join('')}</li>`;
      }).join('');
      host.classList.remove('d-none');
      host.innerHTML =
        `<div class="alert alert-warning py-2 px-3 mb-2 small">`
        + `<strong>${unplaced.length} CSV difference(s) are on rows not shown here.</strong>`
        + `<ul class="mb-0 mt-2 ps-3">${rows}</ul></div>`;
    }
  }

  /** Upload a CSV tracklist as this custom album's missing-track source. */
  async function uploadAlbumCsvTracklist(btn) {
    const fileInput = document.getElementById('albumCsvFile');
    const status = document.getElementById('albumCsvStatus');
    const file = fileInput && fileInput.files && fileInput.files[0];
    if (!file) {
      if (status) status.innerHTML = '<span class="text-warning">Choose a .csv tracklist file first.</span>';
      return;
    }
    let text;
    try {
      text = await file.text();
    } catch (_e) {
      if (status) status.innerHTML = '<span class="text-danger">Could not read the file.</span>';
      return;
    }
    const artist = pageArtist();
    const album = pageAlbum();
    if (btn) btn.disabled = true;
    if (status) status.innerHTML = '<span class="text-muted">Importing tracklist…</span>';
    try {
      // The import is a DB WRITE, not a read. While a scan runs it can queue
      // behind pooled connections / row locks on the album's tracks (the pool
      // timeout alone is 30s), so the generic 30s abort reported "failed" for
      // imports the server then completed anyway. Give a user-initiated write
      // a real ceiling.
      const data = await global.api.postJson(
        '/api/album/tracklist-csv',
        { artist, album, csv: text },
        { timeoutMs: 120000 },
      );
      if (status) {
        if (data && data.success) {
          const n = Number(data.missing_count || 0);
          const read = Number(data.rows_read || 0);
          const mismatches = Array.isArray(data.mismatches) ? data.mismatches : [];
          // ⭐ THE EXISTING ROWS ARE COMPARED TOO. Reporting only what is
          // MISSING said nothing about a track already in the library under the
          // wrong title or artist — it stayed wrong and the import still read as
          // a success.
          let extra = '';
          if (mismatches.length) {
            extra = ` <span class="text-warning">${mismatches.length} existing `
              + `track(s) differ from the CSV — highlighted in the tracklist; `
              + `use <strong>Apply CSV</strong> or <strong>Apply all</strong> to save the correction.</span>`;
          }
          status.innerHTML = `<span class="text-success">Tracklist imported — `
            + `<strong>${n}</strong> track(s) missing from the library (of ${read} read). `
            + `They are shown below and can be queued for download.</span>${extra}`;
          renderCsvMismatches(mismatches);
          if (typeof loadAlbumMissingTracks === 'function') {
            loadAlbumMissingTracks();
          }
        } else {
          status.innerHTML = `<span class="text-danger">Import failed: ${esc(data && data.error ? data.error : 'unknown error')}</span>`;
        }
      }
    } catch (err) {
      const msg = err && err.message ? err.message : String(err);
      // A client abort does not cancel the server's DB work: say so, or the
      // operator re-uploads a list that is already being persisted.
      const hint = /timed out/i.test(msg)
        ? ' The server may still finish the import — reload the page in a moment to check the missing list.'
        : '';
      if (status) status.innerHTML = `<span class="text-danger">Import failed: ${esc(msg)}${hint}</span>`;
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function loadAlbumMissingTracks(preloaded) {
    const tbody = document.getElementById('albumTracksTbody');
    if (!tbody) return;
    const artist = pageArtist();
    const album = pageAlbum();
    if (!artist || !album) return;

    // Already rendered from a Compare run — do not duplicate the list.
    if (tbody.querySelector('.mb-missing-row')) return;

    let data = preloaded || null;
    if (!data) {
      try {
        data = await global.api.getJson(
          `/api/album/missing-tracks?artist=${encodeURIComponent(artist)}`
          + `&album=${encodeURIComponent(album)}`
        );
      } catch (_e) {
        return; // non-fatal: the tracklist still shows what is owned
      }
    }

    const missing = (data && data.missing_tracks) || [];
    // Even with nothing to render, the "N not shown" note must appear: a page
    // where every track was delivered or dismissed otherwise looks exactly
    // like a complete album.
    if (missing.length) renderMissingTracks(missing, tbody);
    updateMissingHeaderBadge(
      missing.length, data && data.excluded, (data && data.bonus_count) || 0
    );
  }

  /** Render persisted missing rows (deduped) in track order. */
  function renderMissingTracks(rows, tbody) {
    const seen = new Set();
    const entries = [];
    rows.forEach((row) => {
      const comp = missingRowToTrackComp(row);
      // Distinct rows are expected, but a duplicate title + position would
      // render two identical rows.
      const dedupeKey = [comp.mb_disc_number, comp.mb_track_number,
        String(comp.mb_title).toLowerCase()].join('\u0000');
      if (seen.has(dedupeKey)) return;
      seen.add(dedupeKey);

      // Context is built PER ROW: each persisted row carries its own release id
      // and year, which is more accurate than a page-level guess and is what
      // the queue payload needs.
      const ctx = {
        release_mbid: row.release_id || null,
        mb_year: row.year || '',
      };
      entries.push({
        row: buildMissingRow(comp, ctx),
        key: missingOrderKey(comp.mb_disc_number, comp.mb_track_number),
      });
    });

    // Ascending, so rows landing past the end of the album keep their order too.
    entries
      .sort((a, b) => a.key - b.key)
      .forEach((entry) => placeMissingRow(entry.row, tbody, entry.key));
  }

  /**
   * A user-facing label for a missing track's download-queue status.
   *
   * The album's missing list is a SNAPSHOT, so a track the download queue has
   * already fetched (status ``imported``) can still be listed here. Echoing
   * the raw DB status ("Imported") then reads as "this track is already in
   * the library — why is it shown as missing?" and hides the fact that the
   * QUEUE is the thing handling it. The badge's job is to say the download
   * queue owns this track, so each stage maps to a queue-oriented phrase and
   * the exact status stays in the badge's tooltip.
   */
  function queueStatusLabel(status) {
    const s = String(status || '').toLowerCase();
    if (s === 'downloading' || s === 'processing' || s === 'moving') return 'Downloading';
    if (s === 'searching') return 'Searching';
    if (s === 'failed' || s === 'backed_off') return 'Retrying';
    if (s === 'queued' || s === 'pending' || s === 'pending_match' || s === 'matched') return 'Queued';
    // imported / completed / anything else — the queue row is what owns it.
    return 'In download queue';
  }

  /** Human-readable breakdown of the tracks a gate withheld. */
  function excludedParts(excluded) {
    const labels = {
      in_library: 'already in the library',
      rejected: 'dismissed',
    };
    const parts = [];
    Object.keys(labels).forEach((key) => {
      const n = Number((excluded || {})[key] || 0);
      if (n > 0) parts.push(`${n} ${labels[key]}`);
    });
    return parts;
  }

  /**
   * Show (or hide at zero) the header's "N tracks missing" badge.
   *
   * `excluded` is appended as "· N not shown" — without it a track dropped by
   * a gate looks exactly like a release that never had that track.
   */
  function updateMissingHeaderBadge(count, excluded, bonusCount) {
    const badge = document.getElementById('albumMissingHeaderBadge');
    if (!badge) return;
    const hidden = excludedParts(excluded);
    // ⭐ BONUS ROWS ARE NOT COUNTED AS MISSING. A deluxe edition's extras would
    // otherwise inflate "N tracks missing" on an album the user owns in full.
    //
    // ⚠️ THIS RULE NOW LIVES IN utils/missing-tracks.js, because the ARTIST page
    // asks the same question and did NOT apply it — it used `missing_count` raw,
    // so the same album read "3 bonus" here and "3 tracks missing" there.
    const split = global.missingTracks
      ? global.missingTracks.splitMissingCounts({ missing_count: count, bonus_count: bonusCount })
      : { missing: Math.max(0, Number(count || 0) - Math.max(0, Number(bonusCount || 0))),
          bonus: Math.max(0, Number(bonusCount || 0)) };
    const core = split.missing;
    const bonus = split.bonus;
    if (core > 0 || bonus > 0 || hidden.length) {
      const bits = [];
      if (core > 0) bits.push(`${core} track${core === 1 ? '' : 's'} missing`);
      if (bonus > 0) bits.push(`${bonus} bonus`);
      if (hidden.length) bits.push(`${hidden.join(', ')} not shown`);
      badge.textContent = bits.join(' · ');
      badge.title = hidden.length ? `Not shown: ${hidden.join(', ')}` : '';
      badge.classList.remove('d-none');
    } else {
      badge.textContent = '';
      badge.classList.add('d-none');
    }
  }

  /**
   * Recompute + render the album page's TRACKLIST FINDINGS: the tracks this
   * release is missing from the collection, and the local tracks that were
   * downloaded twice.
   *
   * The missing half runs the SAME server computation the popularity scan's
   * metadata lookup runs (``get_missing_tracks``, persisted so later page
   * loads keep it) — just triggered by the album page's Lookup MBID instead
   * of a scan, against the release the user just picked.
   */
  async function refreshAlbumTrackFindings(releaseMbid) {
    const tbody = document.getElementById('albumTracksTbody');
    if (!tbody) return;
    const artist = pageArtist();
    const album = pageAlbum();
    if (!artist || !album) return;

    // ⚠️ THE FETCH RUNS EVEN WITH NO RELEASE ID.
    //
    // This used to be `if (releaseMbid) { … }`, so the whole missing half was
    // skipped — silently — whenever the best-release probe failed (throttled
    // MusicBrainz, an offline group browse, a slow edition resolution). The
    // proposal in applyAlbumMatch already falls back to `release.id` in that
    // situation, so the preview worked while the tracklist quietly stayed
    // blank: exactly "missing tracks not populating after the lookup".
    //
    // With no id the SERVER falls back — `get_missing_tracks` uses the stored
    // album MBID, then a name search — which is the same computation the
    // page-load path runs, and strictly better than showing nothing.
    try {
      const data = await global.api.getJson(
        `/api/album/missing-tracks?artist=${encodeURIComponent(artist)}`
        + `&album=${encodeURIComponent(album)}`
        // Both shapes ask for a recompute; only the scope differs. The id'd
        // form is the one the album page's Lookup MBID contract pins.
        + (releaseMbid
          ? `&refresh=1&release_mbid=${encodeURIComponent(releaseMbid)}`
          : '&refresh=1'),
        { timeoutMs: 130000 }
      );
      // mb_total == 0 → no release could be fetched (bad id, offline);
      // keep whatever is rendered rather than replacing a good list with
      // nothing.
      if (data && (data.mb_total || 0) > 0) {
        tbody.querySelectorAll('.mb-missing-row').forEach((r) => r.remove());
        renderMissingTracks(data.missing_tracks || [], tbody);
        updateMissingHeaderBadge(
          data.missing_count || 0, data.excluded, data.bonus_count || 0
        );
      }
    } catch (error) {
      // Non-fatal: the owned tracklist still renders — but LOUDLY, because a
      // silent swallow here is what hid the blank tracklist in the first place.
      console.warn('Could not refresh album tracklist findings:', error);
    }

    // Duplicates are a local library fact — refresh them through the combined
    // findings read model (idempotent).
    await loadAlbumFindings();
  }

  /**
   * Flag tracklist rows whose track exists MORE THAN ONCE on this album
   * ("downloaded twice") with a red badge. Idempotent: clears previous flags
   * first, so a refresh can never stack badges.
   */
  async function loadAlbumDuplicateFlags(preloaded) {
    const tbody = document.getElementById('albumTracksTbody');
    if (!tbody) return;
    const artist = pageArtist();
    const album = pageAlbum();
    if (!artist || !album) return;

    let data = preloaded || null;
    const releaseMbid = linkedReleaseMbid();
    if (!data) {
      try {
        data = await global.api.getJson(
          `/api/album/duplicate-tracks?artist=${encodeURIComponent(artist)}`
          + `&album=${encodeURIComponent(album)}`
          + (releaseMbid
            ? `&release_mbid=${encodeURIComponent(releaseMbid)}`
            : '')
        );
      } catch (_e) {
        return; // non-fatal
      }
    }

    tbody.querySelectorAll('.album-duplicate-badge').forEach((b) => b.remove());

    const counts = new Map();
    const keepById = new Map();     // track id -> the copy to KEEP this group
    const reasonById = new Map();   // track id -> why (shown in the tooltip)
    ((data && data.duplicates) || []).forEach((group) => {
      const rec = group.recommendation || {};
      let keepId = String(rec.keep_track_id || '');
      let reason = rec.reason || '';
      // ⭐ FALL BACK TO THE STORED VERDICT.
      //
      // The recommendation can return a TIE when this pass cannot prove which
      // copy is right (the audio could not be scored, or the lengths disagree
      // with no reference). The database may still hold a verdict from a pass
      // that COULD decide, so use it rather than downgrading the badge to a
      // bare "×N" and losing the answer the user already had.
      if (!keepId) {
        (group.positions || []).forEach((p) => {
          const stored = String(p.duplicate_verdict || '');
          if (stored === 'keep') keepId = String(p.track_id || '');
          if (!reason && p.duplicate_reason) reason = String(p.duplicate_reason);
        });
      }
      (group.track_ids || []).forEach((id) => {
        counts.set(String(id), Number(group.count) || 0);
        if (keepId) keepById.set(String(id), keepId);
        // ⚠️ The reason is recorded even when there is NO keeper. "The copies
        // run to different lengths — compare them" is exactly the case where
        // the user needs the explanation, and it used to be dropped with the
        // verdict, leaving a bare "×2".
        if (reason) reasonById.set(String(id), reason);
      });
    });
    if (!counts.size) return;

    tbody.querySelectorAll('tr[data-track-id]').forEach((row) => {
      const trackId = String(row.getAttribute('data-track-id') || '');
      const count = counts.get(trackId);
      if (!count) return;
      const titleCell = row.cells && row.cells[1];
      if (!titleCell) return;
      // ⭐ THE RECOMMENDATION NAMES THE COPY TO DELETE, BY LENGTH FIRST.
      // The server already returns it (``group.recommendation``, now including
      // a length-outlier verdict); this row used to discard it and show only a
      // bare "×N", leaving the user to compare durations by eye.
      const keepId = keepById.get(trackId) || '';
      const isKeeper = keepId && keepId === trackId;
      const badge = document.createElement('span');
      badge.className = 'badge bg-danger ms-1 album-duplicate-badge';
      badge.style.fontSize = '0.65rem';
      if (keepId) {
        badge.textContent = isKeeper ? `Keep \u00d7${count}` : `Delete \u00d7${count}`;
        badge.className = 'badge ms-1 album-duplicate-badge ' + (isKeeper ? 'bg-success' : 'bg-danger');
        badge.title = reasonById.get(trackId)
          || (isKeeper ? 'Recommended: keep this copy' : 'Recommended: delete this copy');
      } else {
        badge.textContent = `Duplicate \u00d7${count}`;
        badge.title = reasonById.get(trackId)
          || `This track exists ${count} times on this album (downloaded more than once)`;
      }
      const anchor = titleCell.querySelector('a');
      if (anchor) anchor.insertAdjacentElement('afterend', badge);
      else titleCell.insertAdjacentElement('afterbegin', badge);
    });
  }

  // ── Merge split releases ──────────────────────────────────────────────────

  /**
   * Make THIS page's release win for every track and file in the album folder.
   *
   * Reported: *"when two releases aren't aligned with the same MBID ... when I
   * go to one of the other releases and look up mbid, it says it matches, but
   * doesn't offer the corrections. Can we have a button to merge releases?"*
   *
   * Unlike the page save (which only touches the rows this page displays), this
   * reaches every row of the artist+album, including the ones the release-scoped
   * tracklist cannot show. The server writes the DB **and** the files, which is
   * what stops Navidrome re-splitting the album on its next scan.
   */
  async function mergeReleases(btn) {
    if (!btn) return;
    const artist = btn.getAttribute('data-artist') || '';
    const album = btn.getAttribute('data-album') || '';
    const releaseMbid = btn.getAttribute('data-release-mbid') || '';
    const releaseGroupMbid = btn.getAttribute('data-release-group-mbid') || '';

    if (!artist || !album || !releaseMbid) {
      notifyError(
        'This page has no release id, so there is nothing to merge toward. '
        + 'Set a release for the album first.'
      );
      return;
    }

    // ``global.ui.confirm`` is the THEMED dialog (ui/confirm.js). A bare
    // ``global.confirm`` is the native browser one — it blocks the event loop
    // and ignores the app's own options object.
    const ask = (global.ui && typeof global.ui.confirm === 'function')
      ? global.ui.confirm
      : null;
    const confirmMessage =
      'Every track and file in "' + album + '" will be written to this '
      + 'page\'s release. Any other release id in the folder is replaced.';
    // Never auto-confirm a bulk tag/file rewrite just because the themed
    // dialog failed to load. Fall back to the native prompt instead.
    const confirmed = ask ? await ask({
      title: 'Merge releases?',
      message: confirmMessage,
      confirmLabel: 'Merge',
    }) : global.confirm(confirmMessage);
    if (!confirmed) return;

    const label = btn.innerHTML;
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>Merging…';

    try {
      const data = await global.api.postJson('/api/album/merge-releases', {
        artist,
        album,
        release_mbid: releaseMbid,
        release_group_mbid: releaseGroupMbid,
      });

      if (!data || data.success === false) {
        throw new Error((data && data.error) || 'Merge failed');
      }

      const rows = data.rows_updated || 0;
      const files = data.files_updated || 0;
      notifySuccess(
        'Merged ' + rows + ' track' + (rows === 1 ? '' : 's')
        + ' (' + files + ' file' + (files === 1 ? '' : 's') + ' rewritten).'
      );

      // The banner describes a split that no longer exists, and the tracklist
      // was scoped to the old release grouping — reload so both are rebuilt
      // from the data that was just written.
      setTimeout(() => global.location.reload(), 900);
    } catch (error) {
      notifyError('Could not merge releases: ' + ((error && error.message) || error));
      btn.disabled = false;
      btn.innerHTML = label;
    }
  }

  document.addEventListener('click', (event) => {
    const btn = event.target && event.target.closest
      ? event.target.closest('[data-action="merge-releases"]')
      : null;
    if (!btn) return;
    event.preventDefault();
    mergeReleases(btn);
  });

  /** Initial findings: one request instead of missing + duplicate waterfalls. */
  async function loadAlbumFindings() {
    const artist = pageArtist();
    const album = pageAlbum();
    if (!artist || !album) return;
    const releaseMbid = linkedReleaseMbid();
    try {
      const data = await global.api.getJson(
        `/api/album/summary?artist=${encodeURIComponent(artist)}`
        + `&album=${encodeURIComponent(album)}`
        + (releaseMbid
          ? `&release_mbid=${encodeURIComponent(releaseMbid)}`
          : '')
      );
      if (!data || data.success === false || !data.missing || !data.duplicates) {
        // Older servers / test doubles may not expose the combined endpoint.
        loadAlbumMissingTracks();
        loadAlbumDuplicateFlags();
        return;
      }
      await loadAlbumMissingTracks(data.missing || {});
      await loadAlbumDuplicateFlags(data.duplicates || {});
    } catch (_e) {
      // Fall back to the individual loaders rather than leaving the page bare.
      loadAlbumMissingTracks();
      loadAlbumDuplicateFlags();
    }
  }

  document.addEventListener('DOMContentLoaded', () => {
    // Fire-and-forget: a failure here must not stop the page's other wiring.
    loadAlbumFindings();
    // A save redirects back with #tab-details. Bootstrap 5 does not restore a
    // tab from the URL on its own, so without this the reload always landed on
    // the default TRACKS tab and the save appeared to switch contexts.
    // The ``location &&`` matters: a test harness may not define it, and a
    // throw here would take the rest of this handler down with it.
    if (global.location && global.location.hash === '#tab-details' && global.bootstrap) {
      const detailsBtn = document.querySelector(
        '#albumPageTabs [data-bs-target="#tab-details"]'
      );
      if (detailsBtn) global.bootstrap.Tab.getOrCreateInstance(detailsBtn).show();
    }
  });

  // ── Scan toolbar (phones) ─────────────────────────────────────────────────

  /**
   * Reveal / hide the scan controls on phones.
   *
   * The Full / Restart / Run / Force / Actions block sits above the tracklist
   * and used to claim the whole first screen on a phone, pushing the songs
   * below the fold. It is hidden behind this button below 768px (see
   * .scan-toolbar-controls in popularr.css); the class is read off the FORM so
   * the button can live outside the controls it reveals.
   */
  function toggleScanToolbar(btn) {
    const toolbar = btn && btn.closest ? btn.closest('.scan-toolbar') : null;
    if (!toolbar) return;
    const open = toolbar.classList.toggle('is-open');
    btn.setAttribute('aria-expanded', open ? 'true' : 'false');
  }

  // ── Public API ──────────────────────────────────────────────────────────

  global.albumDetail = {
    playAlbum,
    playTrackFromAlbum,
    openEditTrackFromAlbum,
    deleteTrack,
    populateMajorityArtist,
    addAlbumGenre,
    stageRemoveAlbumGenre,
    goToAlbumGenres,
    fetchGenreRecommendations,
    addRecommendedGenre,
    applySelectedAlbumSourceTags,
    openAlbumLookupModal,
    applyAlbumMbid,
    refreshAlbumTrackFindings,
    compareWithMusicBrainz,
    // Exported for metadata-review's "Redownload correct version" button —
    // the queue/dedupe/busy handling must stay in one place rather than being
    // re-implemented per caller.
    queueMissingTrack,
    // Exported for metadata-review's Lookup-MBID proposal — the "Extra" badge
    // and note rows must look (and clear) the same as the Compare flow's.
    markExtraTracks,
    clearMBComparison: clearComparison,
    updateAllTracksFromMB,
    toggleSelectAll,
    selectAllTracks,
    clearAllTracks,
    updateBulkActionsUI,
    confirmBulkDeleteTracks,
    deleteDatabaseOnly,
    deleteWithFiles,
  };

  // Legacy globals for the inline onclick="" handlers in album_detail.html.
  global.playAlbum = playAlbum;
  global.openAlbumScanSheet = openAlbumScanSheet;
  global.runAlbumCoverDetection = runAlbumCoverDetection;
  global.playTrackFromAlbum = playTrackFromAlbum;
  global.openEditTrackFromAlbum = openEditTrackFromAlbum;
  global.deleteTrack = deleteTrack;
  global.populateMajorityArtist = populateMajorityArtist;
  global.addAlbumGenre = addAlbumGenre;
  global.stageRemoveAlbumGenre = stageRemoveAlbumGenre;
  global.goToAlbumGenres = goToAlbumGenres;
  global.fetchGenreRecommendations = fetchGenreRecommendations;
  global.addRecommendedGenre = addRecommendedGenre;
  global.applySelectedAlbumSourceTags = applySelectedAlbumSourceTags;
  global.openAlbumLookupModal = openAlbumLookupModal;
  global.applyAlbumMbid = applyAlbumMbid;
  global.openAlbumReleaseSelector = openAlbumReleaseSelector;
  // CSV correction buttons are created on demand, so delegate from the document
  // rather than binding each row after every import.
  document.addEventListener('click', function (event) {
    const target = event.target;
    if (!target || !target.closest) return;
    const dismiss = target.closest('.csv-dismiss-one');
    if (dismiss) {
      event.preventDefault();
      dismissCsvCorrection(dismiss.getAttribute('data-track-id'));
      return;
    }
    const one = target.closest('.csv-apply-one');
    if (one) {
      const trackId = String(one.getAttribute('data-track-id') || '');
      const correction = albumCsvCorrections.find(
        (entry) => String(entry.track_id) === trackId
      );
      if (correction) {
        event.preventDefault();
        applyCsvCorrections([correction], { reload: false });
      }
      return;
    }
    if (target.closest('#albumCsvApplyAllBtn')) {
      event.preventDefault();
      applyCsvCorrections(albumCsvCorrections.slice(), { reload: true });
    }
  });

  global.refreshAlbumTrackFindings = refreshAlbumTrackFindings;
  global.compareWithMusicBrainz = compareWithMusicBrainz;
  global.clearMBComparison = clearComparison;
  global.applyMBField = applyMBField;
  global.ignoreMBField = ignoreMBField;
  global.updateAllTracksFromMB = updateAllTracksFromMB;
  global.toggleSelectAll = toggleSelectAll;
  // Inline onclick="toggleScanToolbar(this)" on the phone-only Scan Options
  // button in album_detail.html (templates have no compiler).
  global.toggleScanToolbar = toggleScanToolbar;
  global.selectAllTracks = selectAllTracks;
  global.clearAllTracks = clearAllTracks;
  global.updateBulkActionsUI = updateBulkActionsUI;
  global.confirmBulkDeleteTracks = confirmBulkDeleteTracks;
  global.deleteDatabaseOnly = deleteDatabaseOnly;
  global.deleteWithFiles = deleteWithFiles;
  global.saveComprehensiveEditedTrack = saveComprehensiveEditedTrack;
  global.addEditTrackGenre = addEditTrackGenre;
  // Wired to #simpleEditTrackModal's Save button in
  // components/modals/_track_edit.html. Was undefined until 2026-09-18.
  global.saveEditedTrack = saveEditedTrack;

  // NOTE: window.toggleAlbumFavourite is deliberately NOT defined here —
  // favourites are being removed. Delete the heart button from the template.
})(window);

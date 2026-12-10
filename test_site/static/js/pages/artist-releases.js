/* ==========================================================================
   test_site/static/js/pages/artist-releases.js
   Release sections for the artist page (templates/Pages/artist_detail_v2.html).

   ── KEEP IN STEP WITH static/js/artist-releases.js ───────────────────────
   These two files are BYTE-IDENTICAL by design, and
   tests/test_artist_page_contract.py asserts that. The module touches no
   tree-specific global, so one implementation serves both trees:

     escapeHtml   live: js/main.js         rebuilt: js/utils/dom.js
     showToast    live: js/main.js         rebuilt: js/ui/toast.js
     toast        live: (not present)      rebuilt: js/ui/toast.js
     api          live: (not present)      rebuilt: js/utils/api.js
     ui.modal     live: (not present)      rebuilt: js/ui/modal.js
     Player       both: player.js / ui/player.js
     bootstrap    both: base.html

   Every access is feature-detected and prefers the richer helper when it
   exists, so the single body works under either set. Do not "simplify" that
   detection away — it is what makes the duplication safe.

   ── WHAT THIS FILE IS FOR ────────────────────────────────────────────────
   Renders and wires the per-category release lists produced by
   components/_release_section.html:

     * assigns each row a stable tracklist id (derived from artist + title)
     * expands / collapses the tracklist, fetched on first open
     * the per-section All / Library / Missing radio filter
     * the row action buttons (open album, edit, import, MB search, toggle)

   ── THE FILE THAT USED TO DO THIS ────────────────────────────────────────
   `static/js/artist_detail.js` is NOT JavaScript. It is a 5346-line Jinja PAGE
   TEMPLATE whose first line is `{% extends "base.html" %}`, yet the page loads
   it with `<script src>`. The browser parses the Jinja as JS, throws

       SyntaxError: Unexpected token '%'

   on line 1, and discards the ENTIRE file. Every function it defined silently
   ceased to exist — which is the reported "the filter between In Library and
   Missing on the artist page still doesn't work".

   A SyntaxError in one `<script src>` does not stop LATER scripts from running,
   so this module is independent of that repair. See
   tests/test_static_js_is_not_jinja.py, which guards the whole class.

   ── MARKUP CONTRACT (components/_release_section.html) ───────────────────
     .release-section[data-category]            the category card
       .release-section-toggle                  collapse the whole section
       .release-filter-radio[value=all|library|missing|upcoming]
     .release-list[data-category]
         .release-item[data-status=library|missing|upcoming][data-title]
           .release-summary[data-artist][data-album][data-mbid]
             .release-art / .release-art-placeholder
             .release-title
             .album-missing-tracks-badge          filled in here
             .release-actions
               .release-open-btn / .release-edit-btn
               .release-import-btn / .release-mb-search-btn
               .release-toggle-btn
           .release-tracklist > .release-tracklist-content
   ========================================================================== */

(function (global) {
  'use strict';

  var doc = global.document;

  // ── Helpers ─────────────────────────────────────────────────────────────

  function esc(value) {
    if (typeof global.escapeHtml === 'function') return global.escapeHtml(String(value == null ? '' : value));
    return String(value == null ? '' : value).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  /** Same id-mangling the server uses elsewhere, so ids stay URL/DOM safe. */
  function safeForDomId(value) {
    return String(value == null ? '' : value).replace(/\s+/g, '_').replace(/[^\w\-]/g, '_');
  }

  function toastSuccess(message) {
    if (global.toast && typeof global.toast.success === 'function') global.toast.success(message);
    else if (typeof global.showToast === 'function') global.showToast('', message, 'success');
  }

  function toastError(message) {
    if (global.toast && typeof global.toast.error === 'function') global.toast.error(message);
    else if (typeof global.showToast === 'function') global.showToast('', message, 'error');
  }

  function artistName() {
    var el = doc.querySelector('[data-artist-name]');
    return el ? (el.getAttribute('data-artist-name') || '') : '';
  }

  /** Prefers the rebuilt tree's api helper; falls back to raw fetch. */
  function postJson(url, body) {
    if (global.api && typeof global.api.postJson === 'function') {
      return global.api.postJson(url, body || {});
    }
    return fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {}),
    }).then(function (r) { return r.json(); });
  }

  function getJson(url) {
    if (global.api && typeof global.api.getJson === 'function') return global.api.getJson(url);
    return fetch(url, { headers: { Accept: 'application/json' } }).then(function (r) { return r.json(); });
  }

  function showModal(id) {
    // The rebuilt tree wraps Bootstrap's modal in `ui.modal`; the live tree
    // does not. Prefer the wrapper when it exists, else use Bootstrap directly.
    if (global.ui && global.ui.modal && typeof global.ui.modal.show === 'function') {
      var wrapped = doc.getElementById(id);
      if (wrapped) {
        try { global.ui.modal.show(id); return wrapped; } catch (e) { /* fall through */ }
      }
    }
    var el = doc.getElementById(id);
    if (!el) {
      toastError('This dialog is not available on this page.');
      return null;
    }
    if (!global.bootstrap || !global.bootstrap.Modal) return null;
    var instance = global.bootstrap.Modal.getInstance(el) || new global.bootstrap.Modal(el);
    instance.show();
    return el;
  }

  function hideModal(el) {
    if (!el) return;
    if (global.ui && global.ui.modal && typeof global.ui.modal.hide === 'function') {
      try { global.ui.modal.hide(el.id); return; } catch (e) { /* fall through */ }
    }
    if (!global.bootstrap || !global.bootstrap.Modal) return;
    var instance = global.bootstrap.Modal.getInstance(el);
    if (instance) instance.hide();
  }

  // ── Tracklist ids ───────────────────────────────────────────────────────

  /*
    The macro deliberately does NOT emit ids: a release-GROUP title is not
    unique on its own (three self-titled Weezer albums), and only the client
    can see which rows actually collide on one page. Assigning here keeps ids
    unique per rendered page without the server needing to know.
  */
  function wireTracklistIds() {
    var seen = Object.create(null);
    Array.prototype.forEach.call(doc.querySelectorAll('.release-item'), function (item) {
      var summary = item.querySelector('.release-summary');
      var tracklistEl = item.querySelector('.release-tracklist');
      var contentEl = item.querySelector('.release-tracklist-content');
      if (!summary || !tracklistEl || !contentEl) return;

      var base = safeForDomId(summary.getAttribute('data-artist')) + '-' + safeForDomId(summary.getAttribute('data-album'));
      // Disambiguate repeated titles (reissues, self-titled albums).
      var count = seen[base] || 0;
      seen[base] = count + 1;
      if (count > 0) base = base + '-' + count;

      tracklistEl.id = 'tracklist-' + base;
      contentEl.id = 'tracklist-content-' + base;
    });
  }

  // ── Tracklist load / toggle ─────────────────────────────────────────────

  function loadTracklist(item) {
    var summary = item.querySelector('.release-summary');
    var tracklistEl = item.querySelector('.release-tracklist');
    var contentEl = item.querySelector('.release-tracklist-content');
    if (!summary || !tracklistEl || !contentEl) return Promise.resolve();

    // Load once; a re-open reuses what is already there.
    if (tracklistEl.getAttribute('data-loaded') === '1') return Promise.resolve();
    tracklistEl.setAttribute('data-loaded', '1');

    var artist = summary.getAttribute('data-artist') || '';
    var album = summary.getAttribute('data-album') || '';
    var mbid = summary.getAttribute('data-mbid') || '';
    var releaseId = summary.getAttribute('data-release-id') || '';
    /*
      ⚠️ THREE STATES, and `upcoming` must route like `missing`.

      A release that is not out yet has NO `tracks` rows — exactly like a
      missing one — so asking the local /api/album/tracklist for it returns
      nothing and the expander silently looks broken. Only an OWNED album reads
      the local table, so the test is "is it library?", not "is it missing?".
      Treating `upcoming` as not-missing here was the bug this guards.
    */
    var isMissing = item.getAttribute('data-status') !== 'library';

    contentEl.innerHTML = '<div class="text-center py-2"><span class="spinner-border spinner-border-sm"></span> Loading tracks...</div>';

    /*
      OWNED albums read the `tracks` table, which is the source of truth for
      the collection: /api/album/tracklist keys on (artist, album) and the
      repository compares CASE-INSENSITIVELY, because this page selected the
      album with a LOWER() match on the album artist.

      MISSING releases have no `tracks` rows at all, so they must come from
      MusicBrainz — via /api/artist/release/tracklist, which serves the CACHED
      missing_releases.tracklist first (filled in the background) and only
      reaches the API when that cache is empty.

      The URL used to be '/api/musicbrainz/release/tracks?mbid=&release_id='.
      No such route exists — the only match is
      POST /api/album/musicbrainz/release/tracks, a different blueprint, method
      and argument name — so EVERY missing release 404'd. It also read
      data-release-id off the SUMMARY while the attribute only existed on the
      Import button, so the id was always undefined even had the path been
      right. Both are fixed: the attribute is now emitted on the summary (see
      components/_release_section.html) and read here.
    */
    var url = isMissing
      ? '/api/artist/release/tracklist?release_id=' + encodeURIComponent(releaseId) + '&artist=' + encodeURIComponent(artist)
      : '/api/album/tracklist?artist=' + encodeURIComponent(artist) + '&album=' + encodeURIComponent(album) + '&mbid=' + encodeURIComponent(mbid);

    return getJson(url)
      .then(function (data) {
        var tracks = (data && (data.tracklist || data.tracks)) || [];
        if (!tracks.length) {
          contentEl.innerHTML = '<div class="text-muted small py-2">No tracks found.</div>';
          return;
        }
        var html = '<div class="list-group list-group-flush small">';
        tracks.forEach(function (track) {
          var position = track.position || track.number || track.track_number || '';
          var title = track.title || track.name || '';
          html += '<div class="list-group-item d-flex justify-content-between align-items-center bg-transparent text-muted border-secondary py-1">'
            + '<span class="text-truncate">' + (position ? esc(position) + '. ' : '') + esc(title) + '</span>'
            + (track.length || track.duration
                ? '<span class="text-muted small ms-2 flex-shrink-0">' + esc(track.length || track.duration) + '</span>'
                : '')
            + '</div>';
        });
        contentEl.innerHTML = html + '</div>';

        // ⚠️ THE MISSING TRACKS BELONG IN THIS LIST.
        //
        // Reported: "The missing tracks also don't show under the track list on
        // the artist page." This renderer only ever showed `tracks` — the rows
        // in the collection — so an album expanded to 10 entries while the
        // badge beside it said "3 missing", and there was nowhere to see WHICH
        // three. The album page places them inline by disc+track order
        // (album.js placeMissingRow); do the same here.
        //
        // Owned albums only: a missing/upcoming release has no collection rows
        // to be missing FROM, and its tracklist already came from MusicBrainz.
        if (!isMissing) appendMissingTracks(item, contentEl);
      })
      .catch(function () {
        tracklistEl.setAttribute('data-loaded', '0'); // allow a retry
        contentEl.innerHTML = '<div class="text-danger small py-2">Error loading tracks.</div>';
      });
  }

  /**
   * Append this album's missing tracks to its expanded tracklist.
   *
   * ⚠️ BONUS CUTS ARE LABELLED, NOT CALLED "Missing". A deluxe edition's extras
   * are not an incomplete album, so they get a grey "Bonus" badge — the same
   * rule (and the same helper) the album page uses. Without the split this list
   * would contradict the badge above it.
   */
  function appendMissingTracks(item, contentEl) {
    var artist = artistName();
    var summary = item.querySelector('.release-summary');
    var album = summary ? (summary.getAttribute('data-album') || '') : '';
    if (!artist || !album) return;

    // DB-only by default (no `refresh`), so this is a cheap read rather than a
    // MusicBrainz call — the same endpoint the badge above already used.
    getJson('/api/album/missing-tracks?artist=' + encodeURIComponent(artist)
      + '&album=' + encodeURIComponent(album))
      .then(function (data) {
        renderMissingInto(contentEl, (data && data.missing_tracks) || []);
      })
      .catch(function () { /* cosmetic: the tracklist is already usable */ });
  }

  function renderMissingInto(contentEl, rows) {
    if (!rows.length) return;
    var list = contentEl.querySelector('.list-group');
    if (!list) return;

    rows.forEach(function (row) {
      var position = row.track_number || '';
      var title = row.title || '';
      var bonus = Boolean(row && row.is_bonus);
      var queued = String(row.queue_status || '');
      var badge = queued
        ? '<span class="badge bg-info text-dark ms-2" style="font-size:0.65rem;"'
          + ' title="In the download queue (' + esc(queued) + ')">'
          + '<i class="bi bi-download me-1"></i>' + esc(queued) + '</span>'
        : bonus
        ? '<span class="badge bg-secondary ms-2" style="font-size:0.65rem;"'
          + ' title="A bonus/extra track on another edition of this release — '
          + 'not part of the album you own">Bonus</span>'
        : '<span class="badge bg-warning text-dark ms-2" style="font-size:0.65rem;">Missing</span>';

      // The performer, shown only when it is not the album artist — the same
      // rule the album page uses for compilation tracks.
      var trackArtist = String(row.track_artist || '').trim();
      var showArtist = trackArtist && trackArtist.toLowerCase() !== String(artistName() || '').toLowerCase();

      var el = doc.createElement('div');
      el.className = 'list-group-item d-flex justify-content-between align-items-center'
        + ' bg-transparent text-muted border-secondary py-1 artist-missing-track';
      el.innerHTML = '<span class="text-truncate fst-italic">'
        + (position ? esc(position) + '. ' : '') + esc(title)
        + (showArtist ? ' <small class="text-muted">— ' + esc(trackArtist) + '</small>' : '')
        + '</span>'
        + '<span class="flex-shrink-0">' + badge + '</span>';
      list.appendChild(el);
    });

    // Inline placement by disc+track, matching the album page, so a missing
    // track sits where it belongs instead of in a block at the end.
    var entries = Array.prototype.slice.call(list.children);
    entries.sort(function (a, b) {
      return _positionKey(a) - _positionKey(b);
    });
    entries.forEach(function (entry) { list.appendChild(entry); });
  }

  /** Numeric sort key from a row's leading "N." position, else +Infinity. */
  function _positionKey(el) {
    var text = (el.textContent || '').trim();
    var match = text.match(/^(\d+)\./);
    return match ? parseInt(match[1], 10) : Number.MAX_SAFE_INTEGER;
  }

  function toggleTracklist(item) {
    var tracklistEl = item.querySelector('.release-tracklist');
    var icon = item.querySelector('.release-toggle-btn i');
    var btn = item.querySelector('.release-toggle-btn');
    if (!tracklistEl) return;

    var hidden = tracklistEl.style.display === 'none' || !tracklistEl.style.display;
    tracklistEl.style.display = hidden ? '' : 'none';
    if (icon) icon.className = hidden ? 'bi bi-chevron-up' : 'bi bi-chevron-down';
    if (btn) btn.setAttribute('aria-expanded', hidden ? 'true' : 'false');
    if (hidden) loadTracklist(item);
  }

  function wireTracklistToggles() {
    Array.prototype.forEach.call(doc.querySelectorAll('.release-item'), function (item) {
      var summary = item.querySelector('.release-summary');
      var toggleBtn = item.querySelector('.release-toggle-btn');

      if (summary) {
        summary.addEventListener('click', function () { toggleTracklist(item); });
        summary.addEventListener('keydown', function (e) {
          if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); toggleTracklist(item); }
        });
      }
      if (toggleBtn) {
        toggleBtn.addEventListener('click', function (e) { e.stopPropagation(); toggleTracklist(item); });
      }
    });
  }

  // ── Per-section All / Library / Missing filter ──────────────────────────

  /*
    Scoped per section rather than page-wide: a page-wide "Missing" filter hid
    entire categories, so an artist with one missing single and 20 owned albums
    looked like they owned nothing. Each section keeps its own selection.
  */
  function applySectionFilter(section) {
    if (!section) return;
    var checked = section.querySelector('.release-filter-radio:checked');
    var value = checked ? checked.value : 'all';
    var list = section.querySelector('.release-list');
    if (!list) return;

    var visible = 0;
    Array.prototype.forEach.call(list.querySelectorAll('.release-item'), function (item) {
      var show = value === 'all' || item.getAttribute('data-status') === value;
      item.style.display = show ? '' : 'none';
      if (show) visible += 1;
    });

    var note = section.querySelector('.release-empty-note');
    if (note) note.style.display = visible === 0 ? '' : 'none';
  }

  function applyAllSectionFilters() {
    Array.prototype.forEach.call(doc.querySelectorAll('.release-section'), applySectionFilter);
  }

  function wireFilters() {
    // Delegated: the release lists are re-rendered by checkMissingReleases(),
    // so per-element listeners would be lost on every refresh.
    doc.addEventListener('change', function (e) {
      var radio = e.target;
      if (!radio || !radio.classList || !radio.classList.contains('release-filter-radio')) return;
      if (!radio.checked) return;
      applySectionFilter(radio.closest('.release-section'));
    });
  }

  // ── Row action buttons ──────────────────────────────────────────────────

  function wireRowActions() {
    Array.prototype.forEach.call(doc.querySelectorAll('.release-item'), function (item) {
      var summary = item.querySelector('.release-summary');
      if (!summary || item.getAttribute('data-wired') === '1') return;
      item.setAttribute('data-wired', '1');

      var artist = summary.getAttribute('data-artist') || '';
      var album = summary.getAttribute('data-album') || '';

      var editBtn = item.querySelector('.release-edit-btn');
      if (editBtn) {
        editBtn.addEventListener('click', function (e) {
          e.stopPropagation();
          openEditReleaseModal(editBtn.dataset);
        });
      }

      var importBtn = item.querySelector('.release-import-btn');
      if (importBtn) {
        importBtn.addEventListener('click', function (e) {
          e.stopPropagation();
          importMissingRelease(artist, album, importBtn, summary);
        });
      }

      var mbBtn = item.querySelector('.release-mb-search-btn');
      if (mbBtn) {
        mbBtn.addEventListener('click', function (e) {
          e.stopPropagation();
          searchMusicBrainzForAlbum(artist, album);
        });
      }

      /*
        ⚠️ SCAN RELEASE IS FEATURE-DETECTED, and not for tidiness.

        The action opens the shared scan sheet (`js/ui/scan-modal.js`) in the
        ALBUM scope. This module is shared, but the sheet is NOT included by
        every page that renders these rows: `pages/artist_detail_v2.html`
        (both trees) includes it, while the legacy `pages/artist_detail.html`
        imports this macro and does not. A bare call would throw
        `ScanModal is not defined` there and take the whole row's wiring with it.

        When the sheet is absent the item is REMOVED rather than left dead: a
        menu entry that silently does nothing is the exact failure this row's
        redesign exists to remove. The album page's own scan toolbar is still
        reachable from the album the Open button leads to.
      */
      var scanBtn = item.querySelector('.release-scan-btn');
      if (scanBtn) {
        if (global.ScanModal && typeof global.ScanModal.open === 'function') {
          scanBtn.addEventListener('click', function (e) {
            e.stopPropagation();
            global.ScanModal.open({ scope: 'album', artist: artist, album: album });
          });
        } else {
          var scanItem = scanBtn.closest('li');
          (scanItem || scanBtn).remove();
        }
      }
    });
  }

  function wireSectionControls() {
    // Expand / collapse every tracklist in one section.
    Array.prototype.forEach.call(doc.querySelectorAll('.release-section'), function (section) {
      var toggle = section.querySelector('.release-section-toggle');
      if (toggle) {
        toggle.addEventListener('click', function () {
          // Bootstrap's collapse handles visibility; refresh the chevron.
          var body = section.querySelector('.release-section-body');
          var chevron = toggle.querySelector('.section-chevron');
          if (body && chevron) {
            global.setTimeout(function () {
              var shown = body.classList.contains('show');
              chevron.style.transform = shown ? '' : 'rotate(-90deg)';
            }, 0);
          }
        });
      }

      var searchAll = section.querySelector('.release-search-all-btn');
      if (searchAll) {
        searchAll.addEventListener('click', function () {
          if (global.artistPage && typeof global.artistPage.searchAllReleases === 'function') {
            global.artistPage.searchAllReleases(searchAll.getAttribute('data-artist') || artistName());
          } else {
            searchMusicBrainzForAlbum(searchAll.getAttribute('data-artist') || artistName(), '');
          }
        });
      }

      var checkMissing = section.querySelector('.release-check-missing-btn');
      if (checkMissing) {
        checkMissing.addEventListener('click', function () { checkMissingReleases(checkMissing.getAttribute('data-artist') || artistName()); });
      }
    });
  }

  function openEditReleaseModal(data) {
    var el = showModal('editReleaseModal');
    if (!el) return;

    var artist = data.artist || '';
    var album = data.album || '';

    var set = function (id, value) { var f = doc.getElementById(id); if (f) f.value = value == null ? '' : value; };
    var setStatus = function (msg) { var s = doc.getElementById('editReleaseStatus'); if (s) s.textContent = msg || ''; };

    // Seed from the row so the modal is usable immediately and never shows
    // stale values from a previously-opened row.
    set('editReleaseArtist', artist);
    set('editReleaseOriginalTitle', album);
    set('editReleaseTitle', album);
    set('editReleaseArtistField', artist);
    set('editReleaseYear', data.year || '');
    set('editReleaseMbid', data.mbid || '');
    // ⭐ The RELEASE GROUP is what tells two same-named releases apart. The
    // artist page renders one card per release group, so without carrying it
    // here every card's edit opened (and SAVED TO) whichever release the
    // unscoped album route happened to resolve — the reported "selecting edit
    // only shows one item with all the releases inside it".
    set('editReleaseRgid', data.rgid || '');

    // Then load the album's ACTUAL metadata.
    //
    // ⚠️ The row's data-* attributes only carry artist/album/mbid/rgid/year, so
    // every other field would render empty and saving would post blanks over
    // real data. These values come from the album's own tracks through the same
    // precedence the album page uses — one source of truth for both forms.
    setStatus('Loading album metadata…');
    var qs = '?artist=' + encodeURIComponent(artist) + '&album=' + encodeURIComponent(album);
    // Scope the prefill to THIS card's release. Without it a name covering
    // several releases loaded the primary one's values into the other cards'
    // forms, so saving would write one release's metadata onto another's.
    if (data.rgid) qs += '&release_group=' + encodeURIComponent(data.rgid);
    fetch('/api/album/metadata' + qs, { headers: { Accept: 'application/json' } })
      .then(function (r) { return r.json(); })
      .then(function (payload) {
        if (!payload || !payload.success || !payload.metadata) {
          // Never block the edit: the row-seeded values are still usable.
          setStatus(payload && payload.error ? payload.error : 'Could not load album metadata.');
          return;
        }
        var m = payload.metadata;
        Object.keys(m).forEach(function (key) {
          var field = el.querySelector('[name="' + key + '"]');
          if (field && m[key] !== '' && m[key] != null) field.value = m[key];
        });
        // The album artist field is named album_artist and is populated above;
        // re-apply it so a metadata gap cannot blank a required input.
        if (!doc.getElementById('editReleaseArtistField').value) {
          set('editReleaseArtistField', artist);
        }
        setStatus(payload.track_count ? payload.track_count + ' track(s).' : '');
      })
      .catch(function () {
        setStatus('Could not load album metadata — showing the release row values.');
      });
  }

  function importMissingRelease(artist, album, button, summary) {
    /*
      MusicBrainz search → Soulseek download (the queue).

      This used to POST /api/artist/import-release, which despite the
      "Import queued for …" toast does NOT queue anything: it calls
      ``artist_scan_service.import_release()`` — "Import a missing release as
      placeholder track records" — writing one ``tracks`` row per track with
      ``file_path: NULL`` and then deleting the ``missing_releases`` row.

      The artist page builds its OWNED releases from ``SELECT * FROM tracks``
      with no file-path guard, so those placeholder rows made the release
      appear under Releases INSTANTLY, before a single file existed, while its
      missing-releases entry was already gone — neither downloaded nor in the
      library, and the toast promised a queue that was never created.

      2026-08-19 already retired this endpoint from every button
      (documentation/Change Logs/Main/2026-08-19-missing-releases-mb-only-and-import-via-soulseek.md),
      but only in the files it touched; this module is the one the ROUTED
      artist page loads (pages/artist_detail_v2.html), so the placeholder
      behaviour survived here.

      Canonical flow, identical to the missing-releases page: open the shared
      MusicBrainz picker prepopulated with the entry, then queue the release the
      user picks through Soulseek — the flow that actually produces playable
      files.

      ``button``/``summary`` stay in the signature because the caller passes
      them; the picker is its own feedback, so the button is no longer disabled
      (it is only ever hidden behind the modal anyway).
    */
    if (typeof global.openGlobalMbSearch !== 'function') {
      toastError('MusicBrainz search is not available on this page.');
      return;
    }

    global.openGlobalMbSearch(artist, album, function (selectedRelease) {
      if (!selectedRelease) return;
      if (typeof global.downloadMbRelease === 'function') {
        global.downloadMbRelease(selectedRelease.id, selectedRelease.title, selectedRelease.artist, 'slskd');
      } else if (typeof global.downloadReleaseViaSoulseek === 'function') {
        global.downloadReleaseViaSoulseek(selectedRelease.id, selectedRelease.title, selectedRelease.artist);
      } else {
        toastError('Soulseek download is not available on this page.');
      }
    });
  }

  function searchMusicBrainzForAlbum(artist, album) {
    var el = showModal('artistMbSearchModal');
    if (!el) return;

    var label = doc.getElementById('artistMbSearchArtist');
    if (label) label.textContent = album ? artist + ' — ' + album : artist;

    var status = doc.getElementById('artistMbSearchStatus');
    var results = doc.getElementById('artistMbSearchResults');
    var errorEl = doc.getElementById('artistMbSearchError');
    if (status) status.style.display = 'block';
    if (results) results.innerHTML = '';
    if (errorEl) errorEl.style.display = 'none';

    postJson('/api/musicbrainz/search', { query: album ? artist + ' ' + album : artist, artist_only: !album })
      .then(function (data) {
        if (status) status.style.display = 'none';
        var releases = (data && (data.releases || data.results)) || [];
        if (!releases.length) {
          if (results) results.innerHTML = '<div class="text-muted small">No releases found.</div>';
          return;
        }
        var html = '<div class="list-group">';
        releases.forEach(function (rel) {
          var title = rel.title || '';
          var date = rel.date || rel.first_release_date || '';
          html += '<div class="list-group-item d-flex justify-content-between align-items-center bg-transparent text-light border-secondary">'
            + '<span class="text-truncate"><span class="fw-semibold">' + esc(title) + '</span>'
            + (date ? ' <span class="text-muted small">' + esc(String(date).slice(0, 4)) + '</span>' : '')
            + '</span>'
            + '<button type="button" class="btn btn-sm btn-success flex-shrink-0" data-action="mb-download"'
            + ' data-artist="' + esc(artist) + '" data-album="' + esc(title) + '">'
            + '<i class="bi bi-download"></i></button>'
            + '</div>';
        });
        if (results) results.innerHTML = html + '</div>';
      })
      .catch(function () {
        if (status) status.style.display = 'none';
        if (errorEl) { errorEl.textContent = 'MusicBrainz search failed.'; errorEl.style.display = 'block'; }
      });
  }

  // ── Import tracking: mark rows that are already queued ──────────────────

  function markDownloadingRows(ids) {
    if (!ids || !ids.length) return;
    Array.prototype.forEach.call(doc.querySelectorAll('.release-item[data-status="missing"]'), function (item) {
      var summary = item.querySelector('.release-summary');
      if (!summary) return;
      var key = String(summary.getAttribute('data-album') || '').toLowerCase();
      if (ids.indexOf(key) === -1) return;

      var badge = item.querySelector('.release-status-badge');
      if (badge && !badge.getAttribute('data-queued')) {
        badge.setAttribute('data-queued', '1');
        badge.className = 'badge release-status-badge';
        badge.style.backgroundColor = 'rgba(34,211,238,0.15)';
        badge.style.color = '#22d3ee';
        badge.style.border = '1px solid rgba(34,211,238,0.5)';
        badge.textContent = 'Queued';
      }
    });
  }

  function fetchQueuedImports() {
    getJson('/api/musicbrainz/downloads')
      .then(function (data) {
        var downloads = (data && (data.downloads || data.items)) || [];
        var names = downloads
          .map(function (d) { return String(d.album || d.title || '').toLowerCase(); })
          .filter(Boolean);
        markDownloadingRows(names);
      })
      .catch(function () { /* non-fatal: the badge is cosmetic */ });
  }

  // ── Missing-track badges ────────────────────────────────────────────────

  /*
    The inverse of "I can't hide the missing releases that are populated": an
    OWNED album with gaps should advertise them. Only rows that have a
    MusicBrainz id are probed, because the endpoint keys on the MBID.

    WHY THE PROBES ARE BOUNDED AND STAND DOWN DURING A SCAN
    ------------------------------------------------------  
    /api/album/missing-tracks is a SYNCHRONOUS handler that calls
    MusicBrainz, and Quart runs synchronous handlers in the loop's DEFAULT
    executor -- the same pool routes/ui_routes.py::artist_detail uses via
    asyncio.to_thread. MusicBrainz is globally throttled to ~1 req/s by
    api_clients/musicbrainz_http.py::_strict_throttle, which enforces the
    budget by RESERVING a future slot and only then sleeping to it. So one
    probe per owned album, fired at page load, used to:

      1. claim N slots in that throttle, pushing the running scan's own
         MusicBrainz calls ~1.2s x N further out -- the scan looked stuck;
      2. hold one executor thread per probe while it slept; and
      3. starve the default executor, so every other request in the worker,
         including this page's own render, could not start.

    The artist page is reloaded the instant the scan form is POSTed, which is
    exactly why starting a scan from the artist page froze the whole server.

    Two guards, both cheap:
      * MISSING_PROBE_CONCURRENCY caps how many probes are in flight, so this
        page can never monopolise the shared executor or the MB budget.
      * While a scan is running the probes stand down completely
        (data-scan-active="1" on #releases-sections, rendered by the route):
        the scan owns the MusicBrainz budget and is rewriting this data
        anyway. An ABSENT attribute means "not scanning", so an older template
        or a cached script degrades to the safe bounded path, never the storm.
  */

  var MISSING_PROBE_CONCURRENCY = 3;

  function scanIsActive() {
    var marker = doc.getElementById('releases-sections');
    return !!marker && marker.getAttribute('data-scan-active') === '1';
  }

  function fetchMissingTrackCounts() {
    var artist = artistName();
    if (!artist) return;
    if (scanIsActive()) return;

    var jobs = [];
    Array.prototype.forEach.call(doc.querySelectorAll('.release-item[data-status="library"][data-mbid]'), function (item) {
      var summary = item.querySelector('.release-summary');
      var badge = item.querySelector('.album-missing-tracks-badge');
      var mbid = summary && summary.getAttribute('data-mbid');
      if (!badge || !mbid) return;
      jobs.push({ summary: summary, badge: badge, mbid: mbid });
    });
    if (!jobs.length) return;

    var next = 0;

    function runNext() {
      if (next >= jobs.length) return;
      var job = jobs[next++];
      getJson('/api/album/missing-tracks?artist=' + encodeURIComponent(artist)
        + '&album=' + encodeURIComponent(job.summary.getAttribute('data-album') || '')
        + '&mbid=' + encodeURIComponent(job.mbid))
        .then(function (data) {
          /*
            ⚠️ BONUS CUTS ARE NOT MISSING TRACKS.

            This used `data.missing_count` raw, so an album owned in full plus a
            deluxe edition's trailing extras showed "3 missing" here while the
            album page showed "3 bonus" — the reported mismatch. The split comes
            from global.missingTracks, which is the same rule the album page
            applies, and the badge goes green for bonus-only albums so it does
            not read as a gap.
          */
          var text = global.missingTracks
            ? global.missingTracks.missingBadgeText(data)
            : '';
          if (!text) {
            job.badge.style.display = 'none';
            return;
          }
          var counts = global.missingTracks.splitMissingCounts(data);
          job.badge.textContent = text;
          job.badge.style.display = '';
          // A bonus-only album is not an incomplete album: say so in green.
          var bonusOnly = counts.missing === 0 && counts.bonus > 0;
          job.badge.classList.toggle('bg-warning', !bonusOnly);
          job.badge.classList.toggle('text-dark', !bonusOnly);
          job.badge.classList.toggle('bg-success', bonusOnly);
          job.badge.title = bonusOnly
            ? 'Bonus tracks to download — not an album gap'
            : 'Tracks on the release that are not in your collection';
        })
        .catch(function () { /* cosmetic */ })
        .then(runNext);
    }

    // Prime the pool: each completion pulls the next job, so at most
    // MISSING_PROBE_CONCURRENCY requests are ever in flight.
    for (var i = 0; i < MISSING_PROBE_CONCURRENCY; i++) runNext();
  }

  // ── Expanding / collapsing every section's tracklists ───────────────────

  /**
   * Open or shut every SECTION's accordion body.
   *
   * Without this, "Expand All" only revealed tracklists inside sections that
   * were already open, so a section collapsed because it has nothing in the
   * library (see the release-section macro) could never be revealed by the
   * button that claims to expand everything.
   *
   * `aria-expanded` is kept in step rather than relying on the collapse event:
   * the chevron and the "none in your library" hint are both driven by it, and
   * collapsing a section whose body is ALREADY shut fires no event at all —
   * leaving the header stale.
   */
  /**
   * Mark the category jump bar when it is scrolled to its end.
   *
   * The bar is a horizontal scroller on a phone and its last chip sits flush
   * against the card edge, so `artist.css` fades the right edge to say "there is
   * more this way". That fade must come OFF once the reader HAS arrived: the
   * clipped chip is then the one under their thumb, and fading it would hide the
   * thing they scrolled to reach.
   *
   * ⚠️ The class is set here rather than by CSS alone because neither
   * `:has()`-free CSS nor a media query can know the scroll POSITION. Without
   * this the `.at-end` rule would be dead CSS — and this stylesheet's own guard
   * (`test_artist_page_contract.py`) fails on a rule no markup or script reaches.
   *
   * Degrades to no-op: a browser without `mask-image` never applied the fade, so
   * the class is harmless there.
   */
  function wireJumpBarFade() {
    var bars = doc.querySelectorAll('.release-jump-bar');
    Array.prototype.forEach.call(bars, function (bar) {
      // A couple of pixels of slack: sub-pixel scroll positions mean the exact
      // equality never fires on a scaled display, and the fade would stay on
      // after the reader had clearly reached the end.
      var SLACK = 4;

      var update = function () {
        var scrollable = bar.scrollWidth > bar.clientWidth + SLACK;
        var atEnd = bar.scrollLeft + bar.clientWidth >= bar.scrollWidth - SLACK;
        bar.classList.toggle('at-end', !scrollable || atEnd);
      };

      bar.addEventListener('scroll', update, { passive: true });
      // The bar's width changes with the viewport and with the section list, so
      // a one-shot measurement on load would be stale after a rotation.
      if (global.addEventListener) global.addEventListener('resize', update);
      update();
    });
  }

  function setSectionExpanded(section, expand) {
    var body = section.querySelector('.release-section-body');
    var toggle = section.querySelector('.release-section-toggle');
    if (!body) return;

    if (global.bootstrap && global.bootstrap.Collapse) {
      var instance = global.bootstrap.Collapse.getOrCreateInstance(body, { toggle: false });
      if (expand) instance.show();
      else instance.hide();
    } else {
      // No Bootstrap: flip the class directly so the body still responds.
      body.classList.toggle('show', !!expand);
    }
    if (toggle) toggle.setAttribute('aria-expanded', expand ? 'true' : 'false');
  }

  /** Snap back to the state the page was rendered with (used on collapse-all). */
  function restoreInitialSectionState() {
    Array.prototype.forEach.call(doc.querySelectorAll('.release-section'), function (section) {
      setSectionExpanded(section, section.getAttribute('data-auto-collapsed') !== '1');
    });
  }

  function expandAll(expand) {
    var toLoad = [];
    Array.prototype.forEach.call(doc.querySelectorAll('.release-item'), function (item) {
      var tracklistEl = item.querySelector('.release-tracklist');
      var icon = item.querySelector('.release-toggle-btn i');
      var btn = item.querySelector('.release-toggle-btn');
      if (!tracklistEl) return;
      tracklistEl.style.display = expand ? '' : 'none';
      if (icon) icon.className = expand ? 'bi bi-chevron-up' : 'bi bi-chevron-down';
      if (btn) btn.setAttribute('aria-expanded', expand ? 'true' : 'false');
      if (expand) toLoad.push(item);
    });

    // Expand All used to fire one tracklist request per album at once. Cap it
    // to three in flight so a large discography does not stampede the worker.
    if (expand) {
      var next = 0;
      var worker = function () {
        if (next >= toLoad.length) return;
        var item = toLoad[next++];
        Promise.resolve(loadTracklist(item)).catch(function () {}).then(worker);
      };
      for (var i = 0; i < Math.min(3, toLoad.length); i += 1) worker();
    }

    if (expand) {
      // Reveal every section, including ones auto-collapsed for having no
      // library items.
      Array.prototype.forEach.call(doc.querySelectorAll('.release-section'), function (section) {
        setSectionExpanded(section, true);
      });
    } else {
      restoreInitialSectionState();
    }
  }

  // ── Init ────────────────────────────────────────────────────────────────

  function init() {
    // The marker element gates initialisation, so this file is inert on any
    // page that does not render release sections.
    if (!doc.getElementById('releases-sections')) return;

    wireTracklistIds();
    wireTracklistToggles();
    wireFilters();
    wireRowActions();
    wireSectionControls();
    wireJumpBarFade();
    applyAllSectionFilters();
    fetchMissingTrackCounts();
    fetchQueuedImports();

    var expandBtn = doc.getElementById('releasesExpandAllBtn');
    if (expandBtn) expandBtn.addEventListener('click', function () { expandAll(true); });

    var collapseBtn = doc.getElementById('releasesCollapseAllBtn');
    if (collapseBtn) collapseBtn.addEventListener('click', function () { expandAll(false); });

    // MusicBrainz results: one delegated handler rather than inline onclick,
    // so a title containing a quote cannot break the markup.
    doc.addEventListener('click', function (e) {
      var btn = e.target.closest && e.target.closest('[data-action="mb-download"]');
      if (!btn) return;
      openDownloadSearchFor(btn.getAttribute('data-artist'), btn.getAttribute('data-album'));
    });

    // Save handler for the Edit Release modal.
    var saveBtn = doc.getElementById('editReleaseSaveBtn');
    if (saveBtn) {
      saveBtn.addEventListener('click', function () {
        var get = function (id) { var f = doc.getElementById(id); return f ? f.value : ''; };
        var artist = get('editReleaseArtist');
        var original = get('editReleaseOriginalTitle');
        var title = get('editReleaseTitle');
        var year = get('editReleaseYear');

        if (!title) { toastError('A release title is required.'); return; }
        if (!artist) { toastError('An album artist is required.'); return; }

        // ⚠️ Post EVERY field the modal renders, by NAME, from the form itself.
        //
        // The previous version hand-picked three values and never read the MBID
        // box, so the MBID was discarded on save with no error while the handler
        // still reported success. Reading the fields generically means a field
        // added to the markup is posted automatically and cannot be forgotten
        // here — the same reasoning as the modal-mirrors-the-album-page rule.
        var form = new FormData();
        var fields = doc.querySelectorAll('#editReleaseModal [name]');
        Array.prototype.forEach.call(fields, function (field) {
          if (field.disabled) return;
          // Skip the hidden bookkeeping inputs: album_artist is posted below
          // from the visible, editable field, and the hidden ones exist only so
          // the modal can tell where the release was opened from.
          if (field.id === 'editReleaseArtist' || field.id === 'editReleaseOriginalTitle') return;
          form.set(field.name, field.value == null ? '' : field.value);
        });

        // Guarantee the two required values survive even if the generic sweep
        // was skipped (e.g. a browser that excludes empty fields).
        form.set('album_title', title);
        form.set('album_artist', artist);
        if (year) form.set('release_year', year);

        var statusEl = doc.getElementById('editReleaseStatus');
        var setStatus = function (msg) { if (statusEl) statusEl.textContent = msg || ''; };

        saveBtn.disabled = true;
        setStatus('Saving…');

        // ⚠️ ``original`` (the album name the row was rendered with) is the URL
        // KEY, which is what the route looks the album up by. It is not the new
        // title, so it must not be replaced by ``title`` here — a rename has to
        // address the album under its CURRENT name.
        //
        // ⭐ AND the RELEASE GROUP must ride along. An unscoped URL makes the
        // album route pick the PRIMARY release when a name covers several — so
        // editing the second card wrote its values onto the FIRST release's
        // tracks, which is data loss, not just a confusing view.
        var rgid = get('editReleaseRgid');
        var url = '/album/' + global.encodePathSegment(artist) + '/' + global.encodePathSegment(original)
          + (rgid ? '/' + global.encodePathSegment(rgid) : '');
        fetch(url, {
          method: 'POST',
          headers: { Accept: 'application/json' },
          body: form,
        })
          .then(function (r) {
            saveBtn.disabled = false;
            if (r.ok || r.redirected) {
              toastSuccess('Release updated.');
              global.location.reload();
              return null;
            }
            setStatus('Save failed.');
            return r.json().catch(function () { return {}; });
          })
          .then(function (data) {
            if (data && data.error) toastError(data.error);
          })
          .catch(function () {
            saveBtn.disabled = false;
            setStatus('Save failed.');
            toastError('Save failed.');
          });
      });
    }
  }

  /** Bridge to whichever download dialog the page provides. */
  function openDownloadSearchFor(artist, album) {
    if (typeof global.openDownloadSearch === 'function') {
      global.openDownloadSearch(artist, album);
      return;
    }
    // Fall back to the Soulseek search page, which needs no modal.
    var url = '/downloads/search/soulseek?artist=' + encodeURIComponent(artist || '')
      + (album ? '&album=' + encodeURIComponent(album) : '');
    global.location.href = url;
  }

  if (doc.readyState === 'loading') {
    doc.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }

  // Exposed for tests and for other modules on the page.
  global.artistReleases = {
    init: init,
    applyAllSectionFilters: applyAllSectionFilters,
    applySectionFilter: applySectionFilter,
    toggleTracklist: toggleTracklist,
    loadTracklist: loadTracklist,
    expandAll: expandAll,
    safeForDomId: safeForDomId,
  };
})(window);

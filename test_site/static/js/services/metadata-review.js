/* ==========================================================================
   test_site/static/js/services/metadata-review.js
   Album metadata review — preview a MusicBrainz import WITHOUT saving.

   ── WHY THIS EXISTS ───────────────────────────────────────────────────────
   "Lookup MBID" used to fill only a handful of Edit Album fields and leave the
   tracklist alone, so the user had to run "Compare with MusicBrainz" and apply
   changes field-by-field BEFORE the metadata they had just looked up was even
   in the form. This module makes the lookup show the FULL import: every
   album-level and per-track value a metadata import would write, each one as
   an orange bar beneath the field it affects.

   ── THE CONTRACT: NOTHING IS WRITTEN HERE ─────────────────────────────────
   Every proposal is STAGED, never applied:

     * album-level values are written into the form's own inputs;
     * per-track changes are serialised into #staged_track_updates (a hidden
       input) and posted with the form.

   So a lookup stays harmless — a wrong release is discarded by simply
   reloading the page — and the whole review becomes ONE atomic save when the
   user presses Save Metadata. That is the behaviour applyAlbumMatch()'s header
   already promised ("only fills the form"), now extended to the tracklist.

   ── WHY A SEPARATE ROW CLASS ──────────────────────────────────────────────
   The existing "Compare with MusicBrainz" flow uses `.mb-update-row` and its
   Apply button POSTs immediately (`/api/v1/tracks/<id>/apply-mb-field`). The
   rows here are deliberately `.mb-staged-row`: staged, not written. Sharing a
   class would make clearComparison()/updateAllTracksFromMB() pick up rows they
   must not touch, and would make "Apply" mean two different things on the same
   page.
   ========================================================================== */

(function (global) {
  'use strict';

  const PROPOSE_URL = '/api/album/musicbrainz/propose';

  // Album form fields the proposal engine can populate, with the label used in
  // the orange bar when the server has not supplied one.
  const ALBUM_FIELD_LABELS = {
    album_title: 'Album Title',
    album_artist: 'Album Artist',
    album_release_title: 'Release Name',
    album_release_group_disambiguation: 'Album Subtitle',
    album_originalyear: 'Original Year',
    release_year: 'Release Year',
    album_type: 'Album Type',
    album_mbid: 'MusicBrainz Release ID',
    album_release_group_mbid: 'MusicBrainz Release Group ID',
    artist_mbid: 'MusicBrainz Artist ID',
    album_recordlabel: 'Record Label',
    album_catalognumber: 'Catalog Number',
    album_barcode: 'Barcode',
    album_releasedate: 'Release Date',
    album_media: 'Media Format',
    album_releasecountry: 'Release Country',
    album_genres: 'Genres',
  };

  function esc(value) {
    if (global.escapeHtml) return global.escapeHtml(value);
    return String(value == null ? '' : value)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  function notify(message, kind) {
    if (kind === 'error' && global.toast) return global.toast.error(message);
    // ⚠️ 'warning' must reach toast.warning, not toast.success. A stash that
    // FAILED is not a success — reporting it as one is how a review silently
    // disappears on the next reload.
    if (kind === 'warning' && global.toast && global.toast.warning) {
      return global.toast.warning(message);
    }
    if (kind !== 'error' && global.toast) return global.toast.success(message);
    // No toast module (or no kind): stay silent for success, alert for errors.
    if (kind === 'error' || kind === 'warning') global.alert(message);
  }

  /**
   * Surface a server-side persistence failure.
   *
   * Both endpoints return `stash_warning` when the proposal could not be written
   * to the database. Without this the user sees a complete review, approves it,
   * reloads, and finds it gone — with nothing anywhere saying why.
   */
  function reportStashWarning(data) {
    const warning = data && data.stash_warning;
    if (warning) notify(String(warning), 'warning');
  }

  /** POST JSON through the page's api helper when present, else raw fetch. */
  async function postJson(url, body) {
    if (global.api && typeof global.api.postJson === 'function') {
      return global.api.postJson(url, body, { timeoutMs: 130000 });
    }
    const resp = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    const text = await resp.text();
    try {
      return JSON.parse(text);
    } catch (_e) {
      throw new Error('Server returned a non-JSON response (HTTP ' + resp.status + ').');
    }
  }

  function pageArtist() {
    return global._pageData ? global._pageData.artistName : '';
  }

  function pageAlbum() {
    return global._pageData ? global._pageData.albumName : '';
  }

  /**
   * The release GROUP this page is showing, or '' when unlinked.
   *
   * ⚠️ A split album hosts two release groups under one artist+album. The page
   * renders one of them; this is what tells the server which. Read from the
   * template's page data, falling back to the merge button's data attribute so
   * an older template still works.
   */
  function pageReleaseGroupMbid() {
    const fromData = global._pageData
      ? (global._pageData.albumReleaseGroupMbid || global._pageData.albumRgMbid)
      : '';
    const value = String(fromData || '').trim();
    if (value) return value;
    const button = document.getElementById('mergeReleasesBtn');
    return button
      ? String(button.getAttribute('data-release-group-mbid') || '').trim()
      : '';
  }

  function markDirty() {
    if (typeof global.markFormDirty === 'function') {
      global.markFormDirty('albumMetadataForm');
    }
  }

  // ── Album-level form filling + orange bars ───────────────────────────────

  /** Write a value into a form field, flashing it so the change is visible. */
  function fillField(id, value) {
    const field = document.getElementById(id);
    if (!field) return false;
    if (field.tagName === 'SELECT') {
      // Only select an option that EXISTS — inventing one would change what
      // the form submits. Mirrors setAlbumTypeIfPresent().
      const wanted = String(value || '').toLowerCase().trim();
      // An empty proposal must leave the select alone: "".includes(v) is true
      // for EVERY option, so the old containment check fell through to the
      // first one and silently changed the selection.
      if (!wanted) return false;
      const options = Array.from(field.options);
      // EXACT match first. "album" is a SUBSTRING of "album+soundtrack", so a
      // single .find() over the containment predicate landed on the bare
      // "Album" option (which renders before every "Album (…)" option) and
      // dropped the secondary type — the reported "an album match changes
      // Album (Soundtrack) back to Album". Only when no exact option exists
      // does the containment fallback run, and it prefers the MOST SPECIFIC
      // option so a bare category like "soundtrack" still reaches
      // "album+soundtrack".
      const exact = options.find((o) => String(o.value).toLowerCase() === wanted);
      const match = exact || options
        .filter((o) => {
          const v = String(o.value).toLowerCase();
          return v && (wanted.includes(v) || v.includes(wanted));
        })
        .sort((a, b) => String(b.value).length - String(a.value).length)[0];
      if (!match) return false;
      field.value = match.value;
    } else {
      field.value = value;
    }
    field.style.transition = 'background-color 0.3s';
    field.style.backgroundColor = 'var(--accent-color, rgba(255,193,7,.25))';
    setTimeout(() => { field.style.backgroundColor = ''; }, 600);
    return true;
  }

  /** The column/group element a form field lives in (bar anchor). */
  function fieldGroup(field) {
    return field.closest('[class*="col-"]') || field.closest('.form-group')
      || field.parentElement;
  }

  function clearAlbumBars() {
    document.querySelectorAll('.mb-field-suggest').forEach((el) => el.remove());
    document.querySelectorAll('.mb-field-changed').forEach((el) => {
      el.classList.remove('mb-field-changed');
    });
  }

  /**
   * Paint one orange "MusicBrainz recommends" bar beneath a form field.
   *
   * The bar is deliberately informational + dismissible: the value has ALREADY
   * been written into the input, so "Discard" restores the previous value and
   * "Keep" just removes the bar. That keeps the single source of truth (the
   * form) unambiguous — the user always sees the value that will be saved.
   */
  function renderAlbumBar(change) {
    const field = document.getElementById(change.field);
    if (!field) return false;
    const group = fieldGroup(field);
    if (!group) return false;

    const bar = document.createElement('div');
    bar.className = 'mb-field-suggest mt-1 rounded px-2 py-1';
    bar.style.cssText =
      'background:rgba(255,193,7,.14);border-left:3px solid #ffc107;font-size:.75rem;';
    bar.innerHTML =
      '<div class="d-flex align-items-start gap-2 flex-wrap">' +
        '<span class="text-warning-emphasis">' +
          '<i class="bi bi-lightning-fill me-1"></i>' +
          '<strong>' + esc(change.label || change.field) + '</strong>' +
        '</span>' +
        '<span class="text-muted">' +
          (change.current
            ? '<em>' + esc(change.current) + '</em> → '
            : '<em>empty</em> → ') +
          '<strong>' + esc(change.proposed) + '</strong>' +
        '</span>' +
        '<span class="ms-auto d-flex gap-1">' +
          '<button type="button" class="btn btn-warning btn-sm py-0 px-2 mb-keep-field" ' +
            'style="font-size:.7rem;"><i class="bi bi-check-lg"></i> Keep</button>' +
          '<button type="button" class="btn btn-outline-secondary btn-sm py-0 px-2 mb-discard-field" ' +
            'style="font-size:.7rem;"><i class="bi bi-arrow-counterclockwise"></i> Discard</button>' +
        '</span>' +
      '</div>';

    // "Keep" = accept the value already in the field: drop the bar only.
    bar.querySelector('.mb-keep-field').addEventListener('click', () => bar.remove());

    // "Discard" = restore the pre-lookup value and drop the bar.
    bar.querySelector('.mb-discard-field').addEventListener('click', () => {
      fillField(change.field, change.current);
      bar.remove();
      markDirty();
    });

    group.appendChild(bar);
    return true;
  }

  // ── Per-track staging ───────────────────────────────────────────────────

  let staged = {};

  function stagedInput() {
    return document.getElementById('staged_track_updates');
  }

  function syncStagedInput() {
    const input = stagedInput();
    if (input) input.value = JSON.stringify(staged);
  }

  function stagedCount() {
    return Object.keys(staged).length;
  }

  /** Read a track row's display cells so a bar can be anchored to it. */
  function trackRow(trackId) {
    const tbody = document.getElementById('albumTracksTbody');
    if (!tbody) return null;
    return tbody.querySelector('tr[data-track-id="' + (global.CSS && CSS.escape
      ? CSS.escape(String(trackId)) : String(trackId)) + '"]');
  }

  function clearTrackRows() {
    document.querySelectorAll('.mb-staged-row').forEach((el) => el.remove());
    staged = {};
    syncStagedInput();
  }

  /** Remove the "Extra" badges/notes a previous lookup or compare marked. */
  function clearExtraTracks() {
    document.querySelectorAll('.mb-extra-row, .mb-extra-badge-dynamic')
      .forEach((el) => el.remove());
  }

  /**
   * Mark library rows that are NOT in the MusicBrainz release tracklist.
   *
   * ⚠️ LOOKUP MBID IGNORED THESE. ``propose_album_metadata`` returns an
   * ``extra`` list — local rows the comparison could not pair with any release
   * track (a bonus cut, a copy of a track that exists twice, a file from the
   * wrong folder). The review never rendered it, so after a lookup the page
   * showed the metadata matching while the tracks that do not belong to the
   * release stayed invisible. The Compare button already renders them via
   * album.js's ``markExtraTracks``; reuse it so both flows look (and clear)
   * identically.
   */
  function renderExtraTracks(extraTracks) {
    const list = Array.isArray(extraTracks) ? extraTracks : [];
    if (!list.length) return 0;
    const tbody = document.getElementById('albumTracksTbody');
    const escId = (id) => (global.CSS && CSS.escape ? CSS.escape(String(id)) : String(id));
    // The page may be RELEASE-GROUP scoped (a split album): the comparison
    // reads every row of the artist+album, so count only the extras that are
    // actually rendered on this page.
    const visible = tbody
      ? list.filter((extra) => {
          const id = String((extra && extra.library_track_id) || '');
          return id && tbody.querySelector('tr[data-track-id="' + escId(id) + '"]');
        })
      : list;
    if (!visible.length) return 0;
    const detail = global.albumDetail;
    if (detail && typeof detail.markExtraTracks === 'function') {
      detail.markExtraTracks(visible);
      return visible.length;
    }
    return 0;
  }

  function renderTrackRow(entry) {
    const row = trackRow(entry.track_id);
    if (!row) return false;

    // Sit immediately after the track row (and after any bars already added
    // for it, so several changes for one track stack in a stable order).
    let insertAfter = row;
    let sibling = insertAfter.nextElementSibling;
    while (sibling && sibling.classList.contains('mb-staged-row')) {
      insertAfter = sibling;
      sibling = sibling.nextElementSibling;
    }

    const tr = document.createElement('tr');
    tr.className = 'mb-staged-row';
    tr.dataset.trackId = String(entry.track_id);

    const lines = entry.changes.map((change) => {
      const label = change.label || change.field;
      const current = change.current ? '<em>' + esc(change.current) + '</em>' : '<em>empty</em>';
      // The work-relationship cover verdict rides on the change (currently the
      // title) so a "(Cover Version)" marker can be judged — and Ignored —
      // before it is applied.
      const note = change.note
        ? ' <span class="text-muted fst-italic">(' + esc(change.note) + ')</span>'
        : '';
      return '<div><span class="text-muted">' + esc(label) + ':</span> ' +
        current + ' → <strong>' + esc(change.proposed) + '</strong>' + note + '</div>';
    }).join('');

    tr.innerHTML =
      '<td colspan="5" style="padding:.3rem .75rem;border-top:none;">' +
        '<div class="d-flex align-items-start gap-2 flex-wrap rounded px-2 py-1 ' +
             'mb-staged-inner" ' +
             'style="background:rgba(255,193,7,.14);border-left:3px solid #ffc107;">' +
          '<small class="text-warning-emphasis">' +
            '<i class="bi bi-lightning-fill me-1"></i><strong>MusicBrainz:</strong>' +
          '</small>' +
          (entry.mismatch
            ? '<span class="badge bg-danger-subtle text-danger border border-danger-subtle" ' +
              'title="The local track name does not match this release track — ' +
              'check the pairing before applying">name differs from release</span>'
            : '') +
          '<small class="flex-grow-1" style="font-size:.75rem;">' + lines + '</small>' +
          '<button type="button" class="btn btn-warning btn-sm py-0 px-2 mb-stage-toggle" ' +
            'style="font-size:.7rem;white-space:nowrap;">' +
            '<i class="bi bi-check-lg"></i> Included</button>' +
          '<button type="button" class="btn btn-outline-secondary btn-sm py-0 px-2 mb-stage-drop" ' +
            'style="font-size:.7rem;white-space:nowrap;">' +
            '<i class="bi bi-x-lg"></i> Ignore</button>' +
        '</div>' +
      '</td>';

    // Toggle: the row is staged by default (it is a recommendation), and
    // Ignore simply removes it from the staged payload.
    const toggle = tr.querySelector('.mb-stage-toggle');
    const drop = tr.querySelector('.mb-stage-drop');

    function exclude() {
      delete staged[String(entry.track_id)];
      syncStagedInput();
      tr.remove();
      updateSummary();
    }

    drop.addEventListener('click', exclude);
    toggle.addEventListener('click', () => {
      const excluded = toggle.classList.toggle('btn-outline-secondary');
      toggle.classList.toggle('btn-warning', !excluded);
      toggle.innerHTML = excluded
        ? '<i class="bi bi-arrow-counterclockwise"></i> Excluded'
        : '<i class="bi bi-check-lg"></i> Included';
      if (excluded) delete staged[String(entry.track_id)];
      else staged[String(entry.track_id)] = entry;
      syncStagedInput();
      updateSummary();
    });

    insertAfter.insertAdjacentElement('afterend', tr);
    return true;
  }

  function stageTrackChanges(trackChanges) {
    staged = {};
    (trackChanges || []).forEach((entry) => {
      if (!entry || !entry.track_id || !(entry.changes || []).length) return;
      staged[String(entry.track_id)] = entry;
    });
    syncStagedInput();
    (trackChanges || []).forEach(renderTrackRow);
  }

  /**
   * Report tracks whose LENGTH differs from MusicBrainz.
   *
   * Informational only. A file's duration is intrinsic to the audio, so a
   * metadata import cannot write it — these rows carry NO Include/Ignore
   * toggle, because there is nothing to stage. They are shown because a length
   * mismatch is the clearest sign the file is a DIFFERENT VERSION of the
   * recording (a radio edit, a live take), which is exactly what a review
   * should surface rather than quietly "correct" the tags around.
   */
  /**
   * "Redownload the correct version" — the fix for a wrong-version file is a
   * different FILE, not different tags.
   *
   * Built with ``createElement``/``setAttribute`` rather than string
   * concatenation: a track title must never be able to break out of an HTML
   * attribute. The payload mirrors what the missing-track rows send, and the
   * queue function itself lives in ``album.js`` (exported on
   * ``global.albumDetail``) so its dedupe and busy handling stay in one place.
   */
  function buildRedownloadButton(check) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'btn btn-outline-success btn-sm py-0 px-2 ms-auto';
    btn.title = 'Search Soulseek for the correct version of this recording';
    btn.innerHTML = '<i class="bi bi-download me-1"></i>Redownload correct version';
    btn.addEventListener('click', () => {
      const payload = {
        // The row's own artist, not the album's: ``check.artist`` comes from
        // the server's duration checks (library credit, MB credit as
        // fallback).  The album artist stays as the fallback only — on a
        // compilation it is "Various Artists", which finds nothing.
        artist: check.artist || pageArtist(),
        album_artist: pageArtist(),
        album: pageAlbum(),
        title: check.title || '',
        track_number: check.track_number || null,
        disc_number: check.disc_number || null,
        year: null,
        release_id: null, // queueMissingTrack falls back to the linked release
        recording_mbid: check.recording_mbid || null,
        duration: check.duration ? parseInt(check.duration, 10) : null,
        // ⭐ THE FILE THIS DOWNLOAD REPLACES.
        //
        // The whole replacement chain already existed — the queue column
        // (``download_queue.replace_track_id``), ``_delete_replaced_track`` and
        // its call site after a verified import — but NOTHING ever set the
        // value, so the cleanup always no-opped and the wrong-length file
        // stayed beside the new one.
        //
        // Sending it makes "Redownload correct version" do what it says: when
        // the new file verifies and imports, the old library file and its row
        // are removed automatically.
        replace_track_id: check.track_id || null,
      };
      global.albumDetail.queueMissingTrack(payload, btn);
    });
    return btn;
  }

  function renderDurationChecks(checks) {
    const tbody = document.getElementById('albumTracksTbody');
    if (!tbody) return;
    // REPLACES rather than appends: this is now the only writer of these rows
    // (the page-load loader and the Lookup-MBID proposal both funnel through
    // here), so a second render must not double every notice.
    document.querySelectorAll('.mb-duration-row').forEach((el) => el.remove());
    (checks || []).forEach((check) => {
      const row = trackRow(check.track_id);
      if (!row) return;
      let insertAfter = row;
      let sibling = insertAfter.nextElementSibling;
      while (sibling && (sibling.classList.contains('mb-staged-row') ||
                         sibling.classList.contains('mb-duration-row'))) {
        insertAfter = sibling;
        sibling = sibling.nextElementSibling;
      }
      const tr = document.createElement('tr');
      tr.className = 'mb-duration-row';
      tr.dataset.trackId = String(check.track_id);
      tr.innerHTML =
        '<td colspan="5" style="padding:.3rem .75rem;border-top:none;">' +
          '<div class="d-flex align-items-start gap-2 flex-wrap rounded px-2 py-1" ' +
               'style="background:rgba(13,202,240,.12);border-left:3px solid #0dcaf0;">' +
            '<small class="text-info-emphasis">' +
              '<i class="bi bi-clock-history me-1"></i><strong>Length differs:</strong>' +
            '</small>' +
            '<small class="flex-grow-1" style="font-size:.75rem;">' +
              '<em>' + esc(check.library_duration || '—') + '</em> → ' +
              '<strong>' + esc(check.mb_duration || '—') + '</strong> ' +
              '<span class="text-muted">— this is probably a different version of the ' +
              'recording. Nothing to save: a file\'s length cannot be changed by a ' +
              'metadata update.</span>' +
            '</small>' +
          '</div>' +
        '</td>';
      const holder = tr.querySelector('.d-flex');
      if (holder) holder.appendChild(buildRedownloadButton(check));
      insertAfter.insertAdjacentElement('afterend', tr);
    });
  }

  // ── Banner ──────────────────────────────────────────────────────────────

  function bannerHost() {
    const form = document.getElementById('albumMetadataForm');
    return form ? form.querySelector('.card-body') : null;
  }

  function clearBanner() {
    const existing = document.getElementById('mb-review-banner');
    if (existing) existing.remove();
  }

  function updateSummary() {
    const banner = document.getElementById('mb-review-banner');
    if (!banner) return;
    const slot = banner.querySelector('[data-mb-review-count]');
    if (!slot) return;
    const n = stagedCount();
    slot.textContent = n === 0
      ? 'No track changes staged.'
      : n + ' track' + (n === 1 ? '' : 's') + ' staged for saving.';
    const save = banner.querySelector('[data-mb-review-save]');
    if (save) save.disabled = n === 0;
  }

  function showBanner(counts, releaseTitle) {
    clearBanner();
    const host = bannerHost();
    if (!host) return null;

    const banner = document.createElement('div');
    banner.id = 'mb-review-banner';
    banner.className = 'alert alert-warning d-flex align-items-start gap-2 flex-wrap';
    banner.style.cssText = 'font-size:.85rem;';

    const albumCount = counts.album_changes || 0;
    const trackCount = counts.tracks_changed || 0;
    const durationCount = counts.duration_mismatches || 0;
    const extraCount = Number(counts.extra || 0);
    const mismatchCount = Number(counts.mismatched || 0);
    const hasStaged = albumCount > 0 || trackCount > 0;

    banner.innerHTML =
      '<i class="bi bi-lightning-fill"></i>' +
      '<div class="flex-grow-1">' +
        '<strong>' +
          (hasStaged
            ? 'MusicBrainz metadata ready to review' +
              (releaseTitle ? ': ' + esc(releaseTitle) : '')
            : 'No metadata updates to apply' +
              (releaseTitle ? ' for ' + esc(releaseTitle) : '')) +
        '</strong>' +
        (hasStaged
          ? '<div class="text-muted">' +
              albumCount + ' album field' + (albumCount === 1 ? '' : 's') + ' and ' +
              trackCount + ' track' + (trackCount === 1 ? '' : 's') +
              ' can be updated. Nothing is saved until you press Save Metadata.' +
            '</div>'
          : '') +
        (extraCount
          ? '<div class="text-secondary"><strong>' + extraCount + '</strong> ' +
              (extraCount === 1 ? 'track in the library is' : 'tracks in the library are') +
              ' not in this release\'s MusicBrainz tracklist — marked ' +
              '<strong>Extra</strong> below.</div>'
          : '') +
        (mismatchCount
          ? '<div class="text-danger-emphasis"><strong>' + mismatchCount + '</strong> ' +
              (mismatchCount === 1 ? 'track was' : 'tracks were') +
              ' paired with a release track whose name differs — check the pairing ' +
              'before applying.</div>'
          : '') +
        (durationCount
          ? '<div class="text-info-emphasis">' +
              durationCount + ' track' + (durationCount === 1 ? '' : 's') +
              ' have a different LENGTH to MusicBrainz — see the length notes ' +
              'below (informational; a file\'s length cannot be changed).' +
            '</div>'
          : '') +
        (hasStaged ? '<div class="text-muted" data-mb-review-count></div>' : '') +
      '</div>' +
      '<button type="button" class="btn btn-outline-secondary btn-sm py-0 px-2" ' +
        'data-mb-review-dismiss><i class="bi bi-x-lg"></i> Dismiss</button>';

    banner.querySelector('[data-mb-review-dismiss]').addEventListener('click', () => {
      clearAll();
    });

    host.insertBefore(banner, host.firstChild);
    updateSummary();
    return banner;
  }

  /**
   * Notice for a lookup that found NOTHING to save but DID find tracks that are
   * not on the release.
   *
   * Deliberately separate from ``showBanner``: the no-updates contract (pinned
   * by test_no_updates_to_apply) is that the REVIEW banner — the one with the
   * Save/Discard affordances — never appears when there is nothing to write.
   * This notice carries only a Dismiss and never offers a save.
   */
  function showFindingsBanner(counts, releaseTitle) {
    clearBanner();
    const host = bannerHost();
    if (!host) return null;

    const extraCount = Number(counts.extra || 0);
    const mismatchCount = Number(counts.mismatched || 0);

    const banner = document.createElement('div');
    banner.id = 'mb-review-banner';
    banner.className = 'alert alert-warning d-flex align-items-start gap-2 flex-wrap';
    banner.style.cssText = 'font-size:.85rem;';

    banner.innerHTML =
      '<i class="bi bi-exclamation-triangle-fill"></i>' +
      '<div class="flex-grow-1">' +
        '<strong>No metadata updates to apply' +
          (releaseTitle ? ' for ' + esc(releaseTitle) : '') + '</strong>' +
        (extraCount
          ? '<div class="text-secondary"><strong>' + extraCount + '</strong> ' +
              (extraCount === 1 ? 'track in the library is' : 'tracks in the library are') +
              ' not in this release\'s MusicBrainz tracklist — marked ' +
              '<strong>Extra</strong> below.</div>'
          : '') +
        (mismatchCount
          ? '<div class="text-danger-emphasis"><strong>' + mismatchCount + '</strong> ' +
              (mismatchCount === 1 ? 'track was' : 'tracks were') +
              ' paired with a release track whose name differs — check the pairing ' +
              'before applying.</div>'
          : '') +
      '</div>' +
      '<button type="button" class="btn btn-outline-secondary btn-sm py-0 px-2" ' +
        'data-mb-review-dismiss><i class="bi bi-x-lg"></i> Dismiss</button>';

    banner.querySelector('[data-mb-review-dismiss]').addEventListener('click', () => {
      clearAll();
    });

    host.insertBefore(banner, host.firstChild);
    return banner;
  }

  function clearAll() {
    clearBanner();
    clearAlbumBars();
    clearTrackRows();
    clearExtraTracks();
    // ⚠️ ".mb-duration-row" is deliberately NOT cleared here. clearAll is what
    // Save Metadata and "Discard all" both run through, and neither can change
    // a file's LENGTH — so the notice must outlive the proposal it was found
    // with, and disappear only when a fresh comparison says the lengths agree.
  }

  // ── Entry points ────────────────────────────────────────────────────────

  /**
   * Does this proposal actually contain anything a save would write?
   *
   * ⚠️ Duration checks are NOT updates: a file's length cannot be changed by a
   * metadata import, so a proposal whose only content is length notes must
   * read as "nothing to apply". Counts are authoritative when present; the
   * arrays are a fallback for older payloads.
   */
  function proposalHasUpdates(data) {
    if (!data || data.success === false) return false;
    const counts = data.counts || {};
    if (Number(counts.album_changes || 0) > 0) return true;
    if (Number(counts.tracks_changed || 0) > 0) return true;
    if ((data.album_changes || []).length) return true;
    return (data.track_changes || []).some(
      (entry) => entry && (entry.changes || []).length
    );
  }

  /**
   * Fetch the full import proposal for a release and render it.
   *
   * Returns the server's payload (or null on failure) so a caller can tell
   * whether anything was staged. ``data.has_updates`` is always set.
   */
  async function applyProposal(releaseMbid) {
    const mbid = String(releaseMbid || '').trim();
    if (!mbid) return null;

    clearAll();

    let data;
    try {
      data = await postJson(PROPOSE_URL, {
        artist: pageArtist(),
        album: pageAlbum(),
        release_mbid: mbid,
        // ⚠️ THE PAGE'S RELEASE GROUP, SO A SPLIT ALBUM IS READ ONLY FOR THE
        // HALF BEING VIEWED. Without it the server reads both groups' rows and
        // takes "current" values from whichever sorts first, so a correct page
        // can look wrong and an update can inherit the sibling release's fields.
        release_group_mbid: pageReleaseGroupMbid(),
      });
    } catch (error) {
      notify('Could not load MusicBrainz metadata: ' + error.message, 'error');
      return null;
    }

    if (!data || !data.success) {
      notify('Could not load MusicBrainz metadata: ' +
        ((data && data.error) || 'Unknown error'), 'error');
      return null;
    }

    reportStashWarning(data);

    const hasUpdates = proposalHasUpdates(data);
    data.has_updates = hasUpdates;

    const extras = Array.isArray(data.extra) ? data.extra : [];
    const counts = Object.assign({}, data.counts || {});
    if (counts.extra == null) counts.extra = extras.length;
    if (counts.mismatched == null) {
      counts.mismatched = Array.isArray(data.mismatched) ? data.mismatched.length : 0;
    }
    data.counts = counts;

    // ⭐ NOTHING TO APPLY.
    //
    // Reported: after a lookup on an album that already matches MusicBrainz,
    // the review banner still sat there saying "0 album fields and 0 tracks
    // can be updated" with a save/discard affordance. A review of nothing is
    // not a review — clear any bars/banner, keep the informational length
    // notes, and let the caller say "no updates to apply".
    if (!hasUpdates) {
      clearAll();
      // Drop any payload a PREVIOUS proposal left in the hidden input, or the
      // form would still post (and "save") that older review.
      const pendingInput = document.getElementById('pending_recommendations');
      if (pendingInput) pendingInput.value = '';
      // ⚠️ A track NOT ON THE RELEASE is a finding even when there is nothing
      // to update: the metadata matches, but the extra rows must still be
      // marked rather than leaving the page silent.
      counts.extra = renderExtraTracks(extras);
      renderDurationChecks(data.duration_checks || []);
      if (Number(counts.extra || 0) > 0 || Number(counts.mismatched || 0) > 0) {
        showFindingsBanner(counts, data.release_title || '');
      }
      return data;
    }

    (data.album_changes || []).forEach((change) => {
      const id = change.field;
      // Genres are chips + a hidden CSV field, not a plain input.
      if (id === 'album_genres') {
        applyAlbumGenres(change);
        return;
      }
      if (fillField(id, change.proposed)) renderAlbumBar(change);
    });

    stageTrackChanges(data.track_changes || []);
    counts.extra = renderExtraTracks(extras);
    renderDurationChecks(data.duration_checks || []);
    showBanner(counts, data.release_title);

    // The propose endpoint STASHES this proposal server-side so the review
    // survives a reload. Mirror that into #pending_recommendations, exactly
    // like loadPendingRecommendations() does: the Save Metadata handler only
    // discards the stash when this hidden field is present. Without it the
    // first save left the stash behind, the reload re-rendered the same review
    // and marked the form dirty, and the user was asked to save it a second
    // time.
    const pendingInput = document.getElementById('pending_recommendations');
    if (pendingInput) pendingInput.value = JSON.stringify(data);

    renderPendingActions();
    markDirty();
    return data;
  }

  /**
   * Replace the album genre chips with the proposed list.
   *
   * The chips are rendered by the page's own genre code, so the proposals are
   * merged through the page's helpers when they exist; the hidden CSV field is
   * always updated because that is what the form actually posts.
   */
  function applyAlbumGenres(change) {
    const input = document.getElementById('album_genres');
    if (!input) return;
    const proposed = String(change.proposed || '')
      .split(',').map((g) => g.trim()).filter(Boolean);
    if (!proposed.length) return;

    const existing = input.value
      ? input.value.split(',').map((g) => g.trim()).filter(Boolean) : [];
    const merged = existing.slice();
    proposed.forEach((genre) => {
      if (!merged.some((g) => g.toLowerCase() === genre.toLowerCase())) merged.push(genre);
    });
    input.value = merged.join(', ');

    if (typeof global.stageRemoveAlbumGenre === 'function' &&
        typeof global.addAlbumGenre === 'function') {
      // Best effort: let the page re-render its chips from the CSV field.
      const container = document.getElementById('albumGenresContainer');
      if (container) {
        container.innerHTML = '';
        merged.forEach((genre) => {
          const chip = document.createElement('span');
          chip.className = 'badge bg-secondary me-1 mb-1';
          chip.textContent = genre;
          container.appendChild(chip);
        });
      }
    }
    renderAlbumBar(change);
  }

  /**
   * Load recommendations a SCAN stashed for this album (metadata updating set
   * to "Recommend only") and render them exactly like a lookup proposal.
   *
   * The full recommended payload is staged into #pending_recommendations so
   * "Save Metadata" applies it atomically; "Discard" tells the server to drop
   * the stored copy so it never reappears.
   */
  async function loadPendingRecommendations() {
    const url = '/api/album/metadata-recommendations?artist=' +
      encodeURIComponent(pageArtist()) + '&album=' + encodeURIComponent(pageAlbum());

    let data;
    try {
      const resp = await fetch(url);
      const text = await resp.text();
      try {
        data = JSON.parse(text);
      } catch (_e) {
        return null;
      }
    } catch (_e) {
      return null;
    }

    if (!data || !data.success || !data.has_any) return null;
    // A stale stash with nothing that a save could write must not render a
    // review either — same rule as a lookup with no field/track changes.
    if (!proposalHasUpdates(data)) return null;

    // Reuse the lookup renderer so both sources look and behave identically.
    (data.album_changes || []).forEach((change) => {
      if (change.field === 'album_genres') { applyAlbumGenres(change); return; }
      if (fillField(change.field, change.proposed)) renderAlbumBar(change);
    });
    stageTrackChanges(data.track_changes || []);
    // ⚠️ Duration rows are deliberately NOT rendered from the stash — a stash
    // is consumed by Save/Discard, and a length mismatch is neither. They come
    // from loadDurationChecks(), which runs on every page load.
    const counts = Object.assign({}, data.counts || {});
    counts.extra = renderExtraTracks(data.extra || []);
    showBanner(counts, data.release_title || '');

    const pendingInput = document.getElementById('pending_recommendations');
    if (pendingInput) pendingInput.value = JSON.stringify(data);

    renderPendingActions();
    markDirty();
    return data;
  }

  /**
   * Render the album's LENGTH mismatches — on every page load, always.
   *
   * "Length differs" used to be rendered ONLY from a proposal (Lookup MBID, or
   * the recommendations a scan stashed), and both are consumed by Save
   * Metadata: saving cleared the notice while the length itself was untouched,
   * because a metadata save cannot change a file's duration. Reported as
   * *"it shows until the metadata is saved — I want it to stay until the issue
   * is resolved"*.
   *
   * So the rows have their own read path with no stash behind them: this runs
   * whether or not anything is staged, and the rows change only when a FRESH
   * comparison reports that the lengths now agree. There is deliberately no
   * dismiss — the mismatch is either there or it is not.
   */
  async function loadDurationChecks() {
    const url = '/api/album/duration-checks?artist=' +
      encodeURIComponent(pageArtist()) + '&album=' + encodeURIComponent(pageAlbum());

    let data;
    try {
      const resp = await fetch(url);
      const text = await resp.text();
      try {
        data = JSON.parse(text);
      } catch (_e) {
        return null;
      }
    } catch (_e) {
      return null;
    }

    // A FAILED check (MusicBrainz unreachable, nothing bound) must clear
    // nothing: silence is not evidence that the lengths now agree.
    if (!data || !data.success) return null;
    renderDurationChecks(data.duration_checks || []);
    return data;
  }

  /** Add the Discard-all affordance to the review banner. */
  function renderPendingActions() {
    const banner = document.getElementById('mb-review-banner');
    if (!banner || banner.querySelector('[data-mb-review-discard-all]')) return;

    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'btn btn-outline-danger btn-sm py-0 px-2';
    btn.setAttribute('data-mb-review-discard-all', '');
    btn.innerHTML = '<i class="bi bi-trash"></i> Discard all';
    btn.addEventListener('click', discardPendingRecommendations);
    banner.appendChild(btn);
  }

  /** Tell the server to forget the stashed recommendations for this album. */
  async function discardPendingRecommendations() {
    try {
      await postJson('/api/album/metadata-recommendations/discard', {
        artist: pageArtist(),
        album: pageAlbum(),
      });
    } catch (_e) {
      // Non-fatal: the local clear below still gives the user what they asked
      // for; the stored copy will simply be offered again on the next visit.
    }
    const pendingInput = document.getElementById('pending_recommendations');
    if (pendingInput) pendingInput.value = '';
    clearAll();
  }

  /**
   * Re-render album-level bars from the LAST successful proposal, e.g. after
   * the user changed a field by hand.
   */
  global.albumMetadataReview = {
    applyProposal,
    proposalHasUpdates,
    renderExtraTracks,
    loadPendingRecommendations,
    loadDurationChecks,
    discardPendingRecommendations,
    clearAll,
    stagedCount,
    stagedJson: () => JSON.stringify(staged),
    fillField,
    renderAlbumBar,
    ALBUM_FIELD_LABELS,
  };

  // Load the length notices AND any scan-stashed recommendations on page load.
  // Deferred to idle so neither can delay the tracklist render — and the two are
  // independent on purpose: a length mismatch must surface even when nothing
  // at all is staged for this album.
  document.addEventListener('DOMContentLoaded', () => {
    const run = () => {
      loadDurationChecks().catch(() => {});
      loadPendingRecommendations().catch(() => {});
    };
    if (global.requestIdleCallback) global.requestIdleCallback(run);
    else setTimeout(run, 300);
  });
})(window);

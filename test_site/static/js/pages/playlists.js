/* ==========================================================================
   static/js/pages/playlists.js
   /playlists — list smart + regular playlists, view tracks, rename, delete,
   generate, export, CSV import.

   Load order:
       utils/dom.js  →  utils/api.js  →  utils/poller.js
       ui/toast.js  →  ui/modal.js  →  ui/confirm.js  →  ui/button-state.js
       playlists_index.js

   ── WHAT WAS REMOVED ──────────────────────────────────────────────────────
     escapeHtml         → utils/dom.js (also escapes quotes; see bug 1)
     parseJsonOrThrow   → utils/api.js parseJsonResponse
     formatDuration     → kept LOCAL, deliberately (see note below)

   formatDuration here takes PLAIN SECONDS and always renders m:ss — the
   Navidrome track duration field. utils/dom.js's version guesses the unit by
   magnitude (µs / ms / s), so a 3600-second track would render as "1:00"
   there instead of "60:00". Not interchangeable; this copy stays.

   ── BUGS FIXED ────────────────────────────────────────────────────────────
   1. escapeHtml DID NOT ESCAPE QUOTES, AND ITS OUTPUT WENT INTO ATTRIBUTES.
      The local version used `div.textContent = …; return div.innerHTML`,
      which escapes & < > but leaves " and ' intact. That result was then
      interpolated into title="…" in four places — playlistCard's file hint
      and all three track-row cells:
          title="${escapeHtml(track.title)}"
      A track or playlist named  Say "Hello"  closed the attribute early and
      the remainder became live markup. utils/dom.js's escapeHtml escapes all
      five entities, so it is safe in both text and attribute contexts.

   2. THE RENAME BUTTON SENT A STALE FILE NAME.
          file_name: currentPlaylist.source === 'file'
            ? document.getElementById('renameFileName').value.trim()
            : null
      openRenameModal only POPULATES #renameFileName when the playlist is
      .nsp (`source === 'file' && !isM3u`) — for an .m3u it hides the group
      and leaves the input holding whatever the PREVIOUS .nsp rename put
      there. Renaming an .m3u straight after an .nsp therefore posted the
      other playlist's file name. Now the field is cleared when hidden, and
      the payload only includes file_name when the group is actually shown.

   3. submitRename RE-SELECTED THE WRONG PLAYLIST. It reads
      `currentPlaylist.source` AFTER `await loadPlaylists()`, which calls
      resetDetail() and sets `currentPlaylist = null` — so the expression
      threw on a null read, the catch swallowed it as a "Rename failed"
      alert, and the rename had actually succeeded. The source/id are now
      captured before the reload.

   4. THE EXPORT POLL WAS UNBOUNDED. _pollExport rescheduled itself every
      600ms with no overall cap; only transient FAILURES were limited (5
      retries). A job stuck at status "running" polled forever. Now a
      managed poller with a 10-minute ceiling that also stops on teardown.

   5. `alert()` in submitCsvImport was the only native alert left in the
      file, everything else used showAlert(). Now consistent.
   ========================================================================== */

(function (global) {
  'use strict';

  const EXPORT_POLL_MS = 600;
  const EXPORT_MAX_POLLS = 1000;        // ~10 minutes at 600ms
  const EXPORT_MAX_TRANSIENT_RETRIES = 5;
  const TRACKS_TIMEOUT_MS = 30000;

  let playlists = [];
  let currentPlaylist = null;
  let currentTracks = [];
  let tracksLoadedKey = null;
  let playlistFilter = '';
  let csvImportData = null;
  let exportJobId = null;
  let exportPoller = null;
  let exportTransientRetries = 0;
  let exportPlaylist = null;
  let similarSeeds = [];
  let similarSearchResults = [];
  let similarTracks = [];
  let similarSearchTimer = null;
  // Reported by /api/playlists/all: both the Gemini integration and the cover
  // toggle must be configured before the Regenerate button is offered.
  let aiCoverAvailable = false;
  let manualRules = [];
  let ruleOptions = {
    genres: [], countries: [], moods: [],
    year_min: null, year_max: null,
    bpm_min: null, bpm_max: null,
    danceability_min: null, danceability_max: null,
  };
  const selectedPlaylistKeys = new Set();
  let navidromeManageMode = false;
  const RULE_PRIORITY_FIELDS = {
    genres: 'rulePriorityGenres',
    min_stars: 'rulePriorityStars',
    countries: 'rulePriorityCountries',
    cover_mode: 'rulePriorityCover',
    live_mode: 'rulePriorityLive',
    year: 'rulePriorityYear',
    mood: 'rulePriorityMood',
    bpm: 'rulePriorityBpm',
    danceability: 'rulePriorityDanceability',
    acoustic_mode: 'rulePriorityAcoustic',
    remix_mode: 'rulePriorityRemix',
  };
  const RULE_PRIORITY_LABELS = {
    genres: 'Genres', min_stars: 'Stars', countries: 'Country',
    cover_mode: 'Cover', live_mode: 'Live', year: 'Year',
    mood: 'Mood', bpm: 'BPM', danceability: 'Danceability',
    acoustic_mode: 'Acoustic', remix_mode: 'Remix',
  };

  const compactView = global.matchMedia('(max-width: 767.98px)');

  function esc(value) {
    return (global.escapeHtml || ((v) => String(v == null ? '' : v)))(value);
  }

  /**
   * Format a track duration.
   * PLAIN SECONDS only — see the note in the file header about why this is
   * not utils/dom.js's formatDuration.
   */
  function formatDuration(seconds) {
    const n = Number(seconds) || 0;
    const mins = Math.floor(n / 60);
    const secs = Math.floor(n % 60);
    return `${mins}:${String(secs).padStart(2, '0')}`;
  }

  function showAlert(message, isError) {
    const container = document.getElementById('playlistsAlert');
    if (!container) {
      if (isError) global.toast.error(message);
      else global.toast.success(message);
      return;
    }
    container.innerHTML = `
      <div class="alert ${isError ? 'alert-danger' : 'alert-success'} alert-dismissible fade show py-2 small">
        ${esc(message)}
        <button type="button" class="btn-close py-2" data-bs-dismiss="alert" aria-label="Close"></button>
      </div>`;
  }

  function playlistIcon(playlist) {
    return playlist.type === 'smart'
      ? 'bi-stars text-warning'
      : 'bi-collection-play text-primary';
  }

  function isM3u(playlist) {
    const kind = String(playlist.kind || '').toLowerCase();
    const file = String(playlist.file_name || '').toLowerCase();
    return kind === 'm3u' || file.endsWith('.m3u') || file.endsWith('.m3u8');
  }

  /** True when this playlist exposes an editable raw file name (.nsp only). */
  function hasEditableFileName(playlist) {
    return playlist.source === 'file' && !isM3u(playlist);
  }

  // ── Selection (shared by ZIP download and Manage Navidrome) ─────────────

  function playlistKey(playlist) {
    return `${playlist.source}:${playlist.id}`;
  }

  function selectedPlaylists() {
    return playlists.filter((playlist) => selectedPlaylistKeys.has(playlistKey(playlist)));
  }

  function updateSelectionUI() {
    const selected = selectedPlaylists();
    const count = selected.length;
    const bar = document.getElementById('playlistSelectionBar');
    const summary = document.getElementById('playlistSelectionSummary');
    const downloadBtn = document.getElementById('playlistDownloadSelectedBtn');
    const csvBtn = document.getElementById('playlistCsvSelectedBtn');
    const deleteBtn = document.getElementById('playlistDeleteSelectedBtn');
    const cancelLabel = document.getElementById('playlistSelectionCancelLabel');
    const manageBtn = document.querySelector('[data-action="navidrome-manage"]');

    if (bar) bar.classList.toggle('is-visible', navidromeManageMode || count > 0);
    if (bar) bar.classList.toggle('is-managing', navidromeManageMode);
    if (summary) {
      summary.textContent = navidromeManageMode
        ? (count
            ? `${count} selected for deletion`
            : 'Select playlists in the list to delete them from Navidrome or the local Playlists folder')
        : `${count} selected`;
    }
    if (downloadBtn) {
      downloadBtn.classList.toggle('d-none', navidromeManageMode);
      downloadBtn.disabled = count !== 1;
      downloadBtn.title = count === 1
        ? 'Download the selected playlist and all its tracks as a ZIP file'
        : 'Select exactly one playlist to download as a ZIP file';
    }
    if (csvBtn) {
      csvBtn.classList.toggle('d-none', navidromeManageMode);
      csvBtn.disabled = count !== 1;
      csvBtn.title = count === 1
        ? 'Export the selected playlist track list as a CSV'
        : 'Select exactly one playlist to export its track list as a CSV';
    }
    if (deleteBtn) {
      deleteBtn.classList.toggle('d-none', !navidromeManageMode);
      deleteBtn.disabled = count === 0;
    }
    if (cancelLabel) cancelLabel.textContent = navidromeManageMode ? 'Cancel' : 'Clear';
    if (manageBtn) {
      manageBtn.classList.toggle('active', navidromeManageMode);
      manageBtn.setAttribute('aria-pressed', String(navidromeManageMode));
    }
  }

  function togglePlaylistSelection(key, checked, card) {
    if (checked) selectedPlaylistKeys.add(key);
    else selectedPlaylistKeys.delete(key);
    if (card) card.classList.toggle('is-selected', Boolean(checked));
    updateSelectionUI();
  }

  function clearPlaylistSelection() {
    selectedPlaylistKeys.clear();
    navidromeManageMode = false;
    renderList();
    updateSelectionUI();
  }

  // ── Track-list CSV export (one playlist or all playlists) ───────────────

  const TRACK_CSV_COLUMNS = [
    'Playlist', 'Playlist Type', 'Playlist Source', 'Rule Based',
    'Playlist Track Count', 'Position', 'Title', 'Artist', 'Album',
    'Duration', 'Duration (seconds)', 'Rating', 'Track ID',
  ];

  function csvCell(value) {
    const text = value == null ? '' : String(value);
    return /[",\r\n]/.test(text) ? `"${text.replace(/"/g, '""')}"` : text;
  }

  function csvLine(values) {
    return values.map(csvCell).join(',');
  }

  function safeDownloadName(name, fallback) {
    const cleaned = String(name || '').trim()
      .replace(/[\\/:*?"<>|]+/g, '_')
      .replace(/\s+/g, ' ')
      .slice(0, 120);
    return cleaned || fallback;
  }

  function secondsValue(value) {
    const seconds = Number(value);
    return Number.isFinite(seconds) && seconds > 0 ? Math.floor(seconds) : 0;
  }

  function buildTrackListCsv(playlist, tracks) {
    const playlistRows = [
      playlist.name || '',
      playlist.type === 'smart' ? 'smart' : 'regular',
      playlist.source || '',
      playlist.rule_based ? 'true' : 'false',
      playlist.track_count != null ? playlist.track_count : (tracks || []).length,
    ];
    const rows = [csvLine(TRACK_CSV_COLUMNS)];
    (tracks || []).forEach((track, index) => {
      const seconds = secondsValue(track.duration);
      const rating = track.rating != null && track.rating !== '' ? track.rating : '';
      rows.push(csvLine([
        ...playlistRows,
        index + 1,
        track.title || '',
        track.artist || '',
        track.album || '',
        seconds ? formatDuration(seconds) : '',
        seconds || '',
        rating,
        track.id || '',
      ]));
    });
    return `\ufeff${rows.join('\r\n')}\r\n`;
  }

  function downloadCsvText(filename, text) {
    const blob = new Blob([text], { type: 'text/csv;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  async function tracksForCsvExport(playlist) {
    const key = playlistKey(playlist);
    if (currentPlaylist && playlistKey(currentPlaylist) === key && tracksLoadedKey === key) {
      return currentTracks;
    }
    const data = await global.api.postJson('/api/playlists/tracks', {
      id: playlist.id,
      source: playlist.source,
      file_path: playlist.file_path || null,
    }, { timeoutMs: TRACKS_TIMEOUT_MS });
    return data.tracks || [];
  }

  async function exportTrackListCsvFor(playlist, btn) {
    if (!playlist) {
      showAlert('Select a playlist first', true);
      return;
    }
    const actionBtn = btn || document.getElementById('detailExportCsvBtn');
    return global.buttonState.withBusy(actionBtn, 'Exporting…', async () => {
      try {
        const tracks = await tracksForCsvExport(playlist);
        const filename = `${safeDownloadName(playlist.name, 'Playlist')} - tracks.csv`;
        downloadCsvText(filename, buildTrackListCsv(playlist, tracks));
        showAlert(`Exported ${tracks.length} track(s) from "${playlist.name}"`, false);
      } catch (error) {
        console.error('exportTrackListCsvFor:', error);
        showAlert(error.message || 'Could not export the track list', true);
      }
    });
  }

  function exportCurrentTrackListCsv(btn) {
    if (!currentPlaylist) {
      showAlert('Select a playlist first', true);
      return;
    }
    return exportTrackListCsvFor(currentPlaylist, btn);
  }

  function exportSelectedTrackListCsv(btn) {
    const selected = selectedPlaylists();
    if (selected.length !== 1) {
      showAlert('Select exactly one playlist to export its track list as a CSV', true);
      return;
    }
    return exportTrackListCsvFor(selected[0], btn);
  }

  function toggleNavidromeManageMode() {
    navidromeManageMode = !navidromeManageMode;
    updateSelectionUI();
    if (navidromeManageMode) {
      const panel = document.getElementById('playlistListPanel');
      if (panel && typeof panel.scrollIntoView === 'function') {
        panel.scrollIntoView({ behavior: 'smooth', block: 'start' });
      }
      const firstCheckbox = document.querySelector('[data-playlist-select]');
      if (firstCheckbox) firstCheckbox.focus({ preventScroll: true });
    }
  }

  // ── Mobile panel switching (one panel at a time below 992px) ────────────

  function isMobilePlaylistLayout() {
    return global.innerWidth < 992;
  }

  function switchToDetail() {
    const list = document.getElementById('playlistListPanel');
    const detail = document.getElementById('playlistDetailPanel');
    if (!list || !detail) return;
    list.classList.toggle('d-none', isMobilePlaylistLayout());
    detail.classList.remove('d-none');
  }

  function showPlaylistList() {
    const list = document.getElementById('playlistListPanel');
    const detail = document.getElementById('playlistDetailPanel');
    if (!list || !detail) return;
    list.classList.remove('d-none');
    detail.classList.toggle('d-none', isMobilePlaylistLayout());
  }

  function syncPlaylistPanels() {
    const list = document.getElementById('playlistListPanel');
    const detail = document.getElementById('playlistDetailPanel');
    if (!list || !detail) return;
    if (!isMobilePlaylistLayout()) {
      list.classList.remove('d-none');
      detail.classList.remove('d-none');
      return;
    }
    const showDetail = Boolean(currentPlaylist);
    list.classList.toggle('d-none', showDetail);
    detail.classList.toggle('d-none', !showDetail);
  }

  // ── Listing ─────────────────────────────────────────────────────────────

  async function loadPlaylists() {
    const listEl = document.getElementById('playlistList');
    if (!listEl) return;

    listEl.innerHTML = '<p class="text-center text-muted py-4 small">Loading playlists…</p>';
    currentPlaylist = null;
    resetDetail();

    try {
      const data = await global.api.getJson('/api/playlists/all');
      playlists = data.playlists || [];
      aiCoverAvailable = Boolean(data.ai_cover_available);
      const validKeys = new Set(playlists.map(playlistKey));
      for (const key of Array.from(selectedPlaylistKeys)) {
        if (!validKeys.has(key)) selectedPlaylistKeys.delete(key);
      }
      if (!playlists.length) navidromeManageMode = false;
      renderList();
      updateSelectionUI();
      showPlaylistList();
    } catch (error) {
      console.error('loadPlaylists:', error);
      listEl.innerHTML = '<p class="text-center text-muted py-4 small">Could not load playlists</p>';
      showAlert(error.message || 'Could not load playlists', true);
    }
  }

  function renderList() {
    const listEl = document.getElementById('playlistList');
    if (!listEl) return;

    const needle = playlistFilter.trim().toLowerCase();
    const filtered = needle
      ? playlists.filter((p) => (p.name || '').toLowerCase().includes(needle))
      : playlists;

    const smart = filtered.filter((p) => p.type === 'smart');
    const regular = filtered.filter((p) => p.type === 'regular');

    const smartCount = document.getElementById('smartCount');
    const regularCount = document.getElementById('regularCount');
    if (smartCount) smartCount.textContent = String(smart.length);
    if (regularCount) regularCount.textContent = String(regular.length);

    listEl.innerHTML = '';

    if (!filtered.length) {
      listEl.innerHTML = '<p class="text-center text-muted py-4 small">' +
        (needle ? `No playlists match "${esc(playlistFilter.trim())}"` : 'No playlists found') +
        '</p>';
      return;
    }

    const renderGroup = (label, items) => {
      if (!items.length) return;
      listEl.insertAdjacentHTML('beforeend',
        `<div class="small fw-semibold text-muted text-uppercase mt-1 mb-1 px-1">${esc(label)}</div>`);
      items.forEach((item) => listEl.appendChild(playlistCard(item)));
    };

    renderGroup('Smart Playlists', smart);
    renderGroup('Regular Playlists', regular);
    updateSelectionUI();
  }

  function applyPlaylistFilter(value) {
    playlistFilter = value || '';
    renderList();
  }

  function playlistCard(playlist) {
    const card = document.createElement('div');
    const key = playlistKey(playlist);
    const isSelected = selectedPlaylistKeys.has(key);
    const isActive = currentPlaylist
      && currentPlaylist.id === playlist.id
      && currentPlaylist.source === playlist.source;

    const fileHint = playlist.file_name
      ? `<small class="text-muted playlist-card-file text-break" title="${esc(playlist.file_name)}">${esc(playlist.file_name)}</small>`
      : '';
    const countBadge = playlist.rule_based
      ? '<span class="badge bg-info-subtle text-info-emphasis text-nowrap">Rules</span>'
      : `<span class="badge bg-secondary-subtle text-secondary-emphasis text-nowrap">${esc(String(playlist.track_count || 0))} tracks</span>`;

    const cover = playlist.cover_art_url
      ? `<img class="playlist-cover rounded" src="${esc(playlist.cover_art_url)}" alt="" loading="lazy"
              onerror="this.replaceWith(playlistCoverFallback('${esc(playlistIcon(playlist))}'))">`
      : `<span class="playlist-cover rounded d-flex align-items-center justify-content-center"><i class="bi ${playlistIcon(playlist)}"></i></span>`;

    card.className = `card playlist-card ${isActive ? 'border-primary' : ''} ${isSelected ? 'is-selected' : ''}`;
    card.dataset.playlistKey = key;
    card.style.cursor = 'pointer';
    card.innerHTML = `
      <div class="card-body py-2 playlist-card-body d-flex align-items-start gap-2">
        <label class="playlist-select-wrap" title="Select playlist">
          <input type="checkbox" class="form-check-input m-0" data-playlist-select="${esc(key)}"
                 aria-label="Select ${esc(playlist.name)}"${isSelected ? ' checked' : ''}>
        </label>
        ${cover}
        <div class="playlist-card-info flex-grow-1">
          <div class="playlist-card-title-row d-flex align-items-start gap-1">
            <i class="bi ${playlistIcon(playlist)} playlist-card-icon flex-shrink-0"></i>
            <span class="playlist-card-title" title="${esc(playlist.name)}">${esc(playlist.name)}</span>
          </div>
          <div class="playlist-card-meta d-flex align-items-center gap-2 flex-wrap mt-1">
            ${countBadge}
            ${fileHint}
          </div>
        </div>
        <button type="button" class="btn btn-sm btn-outline-secondary py-0 playlist-card-edit" title="Rename playlist">
          <i class="bi bi-pencil"></i>
        </button>
      </div>`;

    const selectInput = card.querySelector('[data-playlist-select]');
    if (selectInput) {
      selectInput.addEventListener('change', (event) => {
        event.stopPropagation();
        togglePlaylistSelection(key, event.target.checked, card);
      });
    }
    card.querySelector('button').addEventListener('click', (event) => {
      event.stopPropagation();
      openRenameModal(playlist.id, playlist.source);
    });
    card.addEventListener('click', (event) => {
      if (event.target.closest && event.target.closest('.playlist-select-wrap')) return;
      selectPlaylist(playlist);
    });
    return card;
  }

  /** The tile shown when a playlist has no art, or its image fails to load. */
  function playlistCoverFallback(iconClass) {
    const span = document.createElement('span');
    span.className = 'playlist-cover rounded d-flex align-items-center justify-content-center';
    span.innerHTML = `<i class="bi ${esc(iconClass || 'bi-collection-play')}"></i>`;
    return span;
  }

  // ── Detail / tracks ─────────────────────────────────────────────────────

  async function selectPlaylist(playlist) {
    currentPlaylist = playlist;
    renderList();      // re-render for active highlighting
    switchToDetail();  // mobile: show detail, hide list

    document.getElementById('detailHeader').classList.remove('d-none');
    document.getElementById('detailEmpty').classList.add('d-none');
    document.getElementById('detailTracksWrap').classList.remove('d-none');
    document.getElementById('detailName').textContent = playlist.name;
    document.getElementById('detailName').title = playlist.name || '';
    document.getElementById('detailComment').textContent = playlist.comment || '';

    // ── Cover art ──────────────────────────────────────────────────────────
    // The URL is server-built and cache-busted per regeneration, so the image
    // is re-pointed on EVERY selection rather than only when it changes.
    const coverEl = document.getElementById('detailCover');
    if (coverEl) {
      if (playlist.cover_art_url) {
        coverEl.src = playlist.cover_art_url;
        coverEl.classList.remove('d-none');
        coverEl.onerror = () => coverEl.classList.add('d-none');
      } else {
        coverEl.classList.add('d-none');
      }
    }

    // The Regenerate button only exists where the feature can work — the server
    // reports the gate, so the UI never offers an action that must fail.
    const regenBtn = document.getElementById('detailRegenerateBtn');
    if (regenBtn) regenBtn.classList.toggle('d-none', !aiCoverAvailable);
    document.getElementById('detailMeta').textContent =
      `${playlist.type === 'smart' ? 'Smart' : 'Regular'} playlist · ` +
      `${playlist.rule_based ? 'rule-based' : (playlist.track_count || 0) + ' tracks'}`;

    // File path subtitle with copy button (file-backed playlists only).
    const pathRow = document.getElementById('detailPathRow');
    const pathEl = document.getElementById('detailPath');
    if (playlist.file_path) {
      pathEl.textContent = playlist.file_path;
      pathEl.title = playlist.file_path;
      pathRow.classList.remove('d-none');
      pathRow.classList.add('d-flex');
    } else {
      pathRow.classList.add('d-none');
      pathRow.classList.remove('d-flex');
    }

    renderTracks([]);
    tracksLoadedKey = null;
    document.getElementById('detailTracks').innerHTML =
      '<tr><td colspan="6" class="text-center text-muted py-4">Loading tracks…</td></tr>';
    document.getElementById('detailStacked').innerHTML =
      '<div class="text-center text-muted py-4 small">Loading tracks…</div>';

    try {
      // A stalled smart-playlist lookup (slow Navidrome) must not leave the
      // panel on "Loading tracks…" forever.
      const data = await global.api.postJson('/api/playlists/tracks', {
        id: playlist.id,
        source: playlist.source,
        file_path: playlist.file_path || null,
      }, { timeoutMs: TRACKS_TIMEOUT_MS });
      renderTracks(data.tracks || []);
      tracksLoadedKey = playlistKey(playlist);
    } catch (error) {
      console.error('selectPlaylist:', error);
      const message = /timed out/i.test(error.message)
        ? 'Timed out loading tracks after 30s — check the Activity Center logs and the Navidrome connection.'
        : (error.message || 'Failed to load tracks');
      document.getElementById('detailTracks').innerHTML =
        `<tr><td colspan="6" class="text-center text-danger py-4">${esc(message)}</td></tr>`;
      document.getElementById('detailStacked').innerHTML =
        `<div class="text-center text-danger py-4 small">${esc(message)}</div>`;
    }
  }

  function renderTracks(tracks) {
    currentTracks = tracks;
    const tableWrap = document.getElementById('detailTableWrap');
    const stackedWrap = document.getElementById('detailStackedWrap');
    if (!tableWrap || !stackedWrap) return;

    if (compactView.matches) {
      renderStackedTracks(tracks);
      tableWrap.classList.add('d-none');
      stackedWrap.classList.remove('d-none');
    } else {
      renderTableTracks(tracks);
      stackedWrap.classList.add('d-none');
      tableWrap.classList.remove('d-none');
    }
  }

  function renderTableTracks(tracks) {
    const tbody = document.getElementById('detailTracks');
    if (!tbody) return;

    if (!tracks.length) {
      tbody.innerHTML =
        '<tr><td colspan="6" class="text-center text-muted py-4">No tracks in this playlist</td></tr>';
      return;
    }

    tbody.innerHTML = tracks.map((track, index) => `
      <tr>
        <td class="text-muted">${index + 1}</td>
        <td class="text-truncate" style="max-width:220px;" title="${esc(track.title)}">${esc(track.title)}</td>
        <td class="text-truncate" style="max-width:160px;" title="${esc(track.artist)}">${esc(track.artist)}</td>
        <td class="text-truncate" style="max-width:160px;" title="${esc(track.album)}">${esc(track.album)}</td>
        <td class="text-end text-nowrap">${esc(formatDuration(track.duration))}</td>
        <td class="text-center">${track.rating ? '<i class="bi bi-star-fill text-warning"></i> ' + esc(String(track.rating)) : ''}</td>
      </tr>`).join('');
  }

  /** Refresh the cover URLs and detail thumbnail after a changed image. */
  function applyCoverCacheBust(bust, coverUrl) {
    if (!currentPlaylist) return;
    const token = bust || Date.now();
    const base = String(
      coverUrl || currentPlaylist.cover_art_url || ''
    ).split('&_cb=')[0];
    const nextUrl = base ? `${base}&_cb=${token}` : '';
    if (nextUrl) {
      currentPlaylist.cover_art_url = nextUrl;
      const match = playlists.find(
        (p) => p.id === currentPlaylist.id && p.source === currentPlaylist.source
      );
      if (match) match.cover_art_url = nextUrl;
      const coverEl = document.getElementById('detailCover');
      if (coverEl) {
        coverEl.classList.remove('d-none');
        coverEl.onerror = () => coverEl.classList.add('d-none');
        coverEl.src = nextUrl;
      }
    }
    renderList();
  }

  async function uploadCover(file, btn) {
    if (!currentPlaylist || !file) return;
    const uploadBtn = btn || document.getElementById('detailUploadCoverBtn');
    return global.buttonState.withBusy(uploadBtn, 'Uploading…', async () => {
      try {
        const form = new FormData();
        form.append('image', file);
        form.append('name', currentPlaylist.name || '');
        form.append('source', currentPlaylist.source || '');
        form.append('id', currentPlaylist.id || '');
        if (currentPlaylist.file_path) form.append('file_path', currentPlaylist.file_path);
        const response = await fetch('/api/playlist/upload-cover', {
          method: 'POST',
          body: form,
          credentials: 'same-origin',
        });
        const data = await response.json().catch(() => ({}));
        if (!response.ok || !data.ok) {
          throw new Error(data.error || `Cover upload failed (${response.status})`);
        }
        applyCoverCacheBust(data.cache_bust, data.cover_url);
        if (data.navidrome_synced) {
          showAlert('Custom cover saved and synced to Navidrome.', false);
        } else if (data.navidrome_error) {
          showAlert(
            `Custom cover saved locally. Navidrome sync failed: ${data.navidrome_error}`,
            false
          );
        } else {
          showAlert('Custom cover saved locally.', false);
        }
      } catch (error) {
        console.error('uploadCover:', error);
        showAlert(error.message || 'Cover upload failed', true);
      }
    });
  }

  function handleCoverFileSelected(event) {
    const input = event.target;
    const file = input && input.files && input.files[0];
    input.value = '';
    if (file) uploadCover(file);
  }

  /**
   * Regenerate the selected playlist's cover with Gemini.
   *
   * The AI brief comes from the playlist NAME (the server strips the configured
   * "{genre} - Top Tracks" affixes), so this works for any playlist the user
   * points it at — not only the auto-generated genre ones.
   *
   * The button is disabled for the duration: generation is a multi-second
   * billable call and a double-click would spend quota twice.
   */
  async function regenerateCover() {
    if (!currentPlaylist) return;
    const btn = document.getElementById('detailRegenerateBtn');
    if (!btn || btn.disabled) return;

    const original = btn.innerHTML;
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner-border spinner-border-sm"></span> Generating…';

    try {
      const data = await global.api.postJson('/api/playlist/regenerate-cover', {
        id: currentPlaylist.id,
        source: currentPlaylist.source,
        name: currentPlaylist.name,
      });
      if (!data || !data.ok) {
        throw new Error((data && data.error) || 'Cover generation failed');
      }

      // The cover is replaced but the thumbnail URL is unchanged, so the browser
      // would serve its cached copy — append the server's cache-bust token.
      applyCoverCacheBust(data.cache_bust || Date.now());
      showAlert(data.status === 'skipped'
        ? 'Cover already up to date.'
        : 'New cover art generated.');
    } catch (error) {
      console.error('regenerateCover:', error);
      showAlert(error.message || 'Cover generation failed', true);
    } finally {
      btn.disabled = false;
      btn.innerHTML = original;
    }
  }

  /**
   * Mobile compact rows: Title (bold) / Artist • Album (muted) on the left,
   * duration + stars on the right — no horizontal scrolling.
   */
  function renderStackedTracks(tracks) {
    const container = document.getElementById('detailStacked');
    if (!container) return;

    if (!tracks.length) {
      container.innerHTML =
        '<div class="text-center text-muted py-4 small">No tracks in this playlist</div>';
      return;
    }

    container.innerHTML = tracks.map((track, index) => {
      const artist = esc(track.artist || '');
      const album = esc(track.album || '');
      return `
        <div class="border rounded p-2 d-flex justify-content-between align-items-center gap-2">
          <div style="min-width:0">
            <div class="fw-semibold text-truncate" title="${esc(track.title)}">${index + 1}. ${esc(track.title)}</div>
            <div class="small text-muted text-truncate">${artist}${album ? ' • ' + album : ''}</div>
          </div>
          <div class="text-end text-nowrap">
            <div class="small">${esc(formatDuration(track.duration))}</div>
            ${starRating(track.rating)}
          </div>
        </div>`;
    }).join('');
  }

  function starRating(rating) {
    const count = Math.max(0, Math.min(5, Math.round(Number(rating) || 0)));
    if (!count) return '';
    return `<span class="text-warning small">${'⭐'.repeat(count)}</span>`;
  }

  function resetDetail() {
    const ids = ['detailHeader', 'detailEmpty', 'detailTracksWrap',
      'detailTracks', 'detailStacked', 'detailPathRow'];
    if (ids.some((id) => !document.getElementById(id))) return;

    document.getElementById('detailHeader').classList.add('d-none');
    document.getElementById('detailEmpty').classList.remove('d-none');
    document.getElementById('detailTracksWrap').classList.add('d-none');
    document.getElementById('detailTracks').innerHTML = '';
    document.getElementById('detailStacked').innerHTML = '';
    document.getElementById('detailPathRow').classList.add('d-none');
    document.getElementById('detailPathRow').classList.remove('d-flex');
    // Drop the previous playlist's cover AND its onerror handler — a stale
    // handler would hide the next playlist's image if that one also failed.
    const cover = document.getElementById('detailCover');
    if (cover) {
      cover.removeAttribute('src');
      cover.onerror = null;
      cover.classList.add('d-none');
    }
    currentTracks = [];
    tracksLoadedKey = null;
  }

  // ── Copy path ───────────────────────────────────────────────────────────

  async function copyPath() {
    const path = document.getElementById('detailPath')?.textContent || '';
    if (!path) return;

    try {
      await navigator.clipboard.writeText(path);
    } catch (_error) {
      // Clipboard API unavailable (insecure context) — fall back to a
      // temporary input + execCommand.
      const input = document.createElement('input');
      input.value = path;
      document.body.appendChild(input);
      input.select();
      try {
        document.execCommand('copy');
      } catch (_error2) {
        showAlert('Could not copy path', true);
        input.remove();
        return;
      }
      input.remove();
    }
    showAlert('Path copied to clipboard', false);
  }

  // ── Rename ──────────────────────────────────────────────────────────────

  /**
   * Open the rename modal.
   * Called from card buttons with explicit id/source, or from the header
   * with no args (uses currentPlaylist).
   */
  function openRenameModal(id, source) {
    let target = currentPlaylist;
    if (id || source) {
      target = playlists.find((p) => p.id === id && p.source === source) || currentPlaylist;
    }
    if (!target) return;

    currentPlaylist = target;
    document.getElementById('renameName').value = target.name || '';

    // Generated .m3u playlists derive their file name from the playlist
    // name — only .nsp smart playlists expose the raw file name field.
    const editable = hasEditableFileName(target);
    const group = document.getElementById('renameFileGroup');
    const fileInput = document.getElementById('renameFileName');
    const pathLabel = document.getElementById('renameFilePath');

    group.style.display = editable ? '' : 'none';

    if (editable) {
      fileInput.value = target.file_name ? target.file_name.replace(/\.nsp$/i, '') : '';
      pathLabel.textContent = target.file_path ? `Currently: ${target.file_path}` : '';
    } else {
      // CLEAR when hidden. Previously the stale value from a previous .nsp
      // rename stayed in the input and was posted for the next .m3u rename.
      fileInput.value = '';
      pathLabel.textContent = '';
    }

    const modalEl = document.getElementById('renameModal');
    if (modalEl && global.modal) global.modal.show(modalEl);
    document.getElementById('renameName').focus();
  }

  async function submitRename() {
    if (!currentPlaylist) return;

    const name = document.getElementById('renameName').value.trim();
    if (!name) {
      showAlert('Playlist name is required', true);
      return;
    }

    // Captured BEFORE the reload: loadPlaylists() sets currentPlaylist to
    // null, so reading these afterwards threw and the catch reported a
    // "Rename failed" for a rename that had actually succeeded.
    const target = currentPlaylist;
    const editable = hasEditableFileName(target);

    const payload = { id: target.id, source: target.source, name };
    if (editable) {
      payload.file_name = document.getElementById('renameFileName').value.trim();
    }

    const button = document.querySelector('#renameModal .modal-footer .btn-primary');
    return global.buttonState.withBusy(button, 'Saving…', async () => {
      try {
        const data = await global.api.postJson('/api/playlists/rename', payload);

        const modalEl = document.getElementById('renameModal');
        if (modalEl && global.modal) global.modal.hide(modalEl);
        showAlert(`Renamed playlist to "${name}"`, false);

        await loadPlaylists();

        const match = target.source === 'file'
          ? playlists.find((p) => p.file_path === data.file_path)
          : playlists.find((p) => p.id === target.id && p.source === 'navidrome');
        if (match) selectPlaylist(match);
      } catch (error) {
        console.error('submitRename:', error);
        showAlert(error.message || 'Rename failed', true);
      }
    });
  }

  // ── Delete ──────────────────────────────────────────────────────────────

  function openDeleteModal() {
    if (!currentPlaylist) return;
    document.getElementById('deleteName').textContent = currentPlaylist.name;
    document.getElementById('deleteHint').textContent = currentPlaylist.source === 'file'
      ? `Removes ${currentPlaylist.file_name || 'the playlist file'} from the Playlists folder. This cannot be undone.`
      : 'Deletes the playlist from Navidrome. This cannot be undone.';

    const modalEl = document.getElementById('deleteModal');
    if (modalEl && global.modal) global.modal.show(modalEl);
  }

  async function submitDelete() {
    if (!currentPlaylist) return;

    const target = currentPlaylist;
    const button = document.querySelector('#deleteModal .modal-footer .btn-danger');

    return global.buttonState.withBusy(button, 'Deleting…', async () => {
      try {
        await global.api.postJson('/api/playlists/delete', {
          id: target.id,
          source: target.source,
          file_path: target.file_path || null,
        });

        const modalEl = document.getElementById('deleteModal');
        if (modalEl && global.modal) global.modal.hide(modalEl);
        showAlert(`Deleted playlist "${target.name}"`, false);
        await loadPlaylists();
      } catch (error) {
        console.error('submitDelete:', error);
        showAlert(error.message || 'Delete failed', true);
      }
    });
  }

  // ── Similar tracks builder ──────────────────────────────────────────────

  function renderSimilarSeeds() {
    const countEl = document.getElementById('similarSeedCount');
    const listEl = document.getElementById('similarSeedSelected');
    if (countEl) countEl.textContent = `(${similarSeeds.length}/5 selected)`;
    if (!listEl) return;
    if (!similarSeeds.length) {
      listEl.innerHTML = '<div class="text-muted small">No seed songs selected yet.</div>';
      return;
    }
    listEl.innerHTML = similarSeeds.map((seed, index) => `
      <div class="d-flex align-items-center justify-content-between gap-2 border rounded px-2 py-1 small">
        <div class="text-truncate" style="min-width:0">
          <strong>${esc(seed.title)}</strong>
          <span class="text-muted"> — ${esc(seed.artist || '')}</span>
        </div>
        <button type="button" class="btn btn-sm btn-outline-danger py-0 px-1"
                data-action="playlists-similar-remove-seed" data-index="${index}" title="Remove seed">
          <i class="bi bi-x-lg"></i>
        </button>
      </div>`).join('');
  }

  function renderSimilarSearchResults() {
    const el = document.getElementById('similarSeedResults');
    if (!el) return;
    if (!similarSearchResults.length) {
      el.innerHTML = '';
      return;
    }
    const selectedIds = new Set(similarSeeds.map((seed) => String(seed.id)));
    const canAdd = similarSeeds.length < 5;
    el.innerHTML = similarSearchResults.map((song, index) => {
      const already = selectedIds.has(String(song.id));
      return `
        <button type="button" class="list-group-item list-group-item-action py-1 small text-start"
                data-action="playlists-similar-add-seed" data-index="${index}"
                ${already || !canAdd ? 'disabled' : ''}>
          <span class="fw-semibold">${esc(song.title)}</span>
          <span class="text-muted"> — ${esc(song.artist || '')}${song.album ? ' · ' + esc(song.album) : ''}</span>
          ${already ? '<span class="badge bg-secondary ms-1">selected</span>' : ''}
        </button>`;
    }).join('');
  }

  function openSimilarModal() {
    similarSeeds = [];
    similarSearchResults = [];
    similarTracks = [];
    const searchEl = document.getElementById('similarSeedSearch');
    if (searchEl) searchEl.value = '';
    const resultsEl = document.getElementById('similarSeedResults');
    if (resultsEl) resultsEl.innerHTML = '';
    const resultEl = document.getElementById('similarResult');
    if (resultEl) {
      resultEl.classList.add('d-none');
      resultEl.innerHTML = '';
    }
    const createBtn = document.getElementById('similarCreateBtn');
    if (createBtn) createBtn.disabled = true;
    renderSimilarSeeds();
    const modalEl = document.getElementById('similarTracksModal');
    if (modalEl && global.modal) global.modal.show(modalEl);
    if (searchEl) searchEl.focus();
  }

  async function searchSimilarSeeds(query) {
    const q = String(query || '').trim();
    if (q.length < 2) {
      similarSearchResults = [];
      renderSimilarSearchResults();
      return;
    }
    try {
      const data = await global.api.postJson('/api/playlist/search-songs', { query: q });
      similarSearchResults = data.songs || [];
      renderSimilarSearchResults();
    } catch (error) {
      console.error('searchSimilarSeeds:', error);
      similarSearchResults = [];
      renderSimilarSearchResults();
    }
  }

  function addSimilarSeed(index) {
    if (similarSeeds.length >= 5) {
      showAlert('You can select up to five seed songs.', true);
      return;
    }
    const song = similarSearchResults[index];
    if (!song) return;
    if (similarSeeds.some((seed) => String(seed.id) === String(song.id))) return;
    similarSeeds.push({
      id: song.id,
      title: song.title || '',
      artist: song.artist || '',
      album: song.album || '',
    });
    similarSearchResults = [];
    const searchEl = document.getElementById('similarSeedSearch');
    if (searchEl) searchEl.value = '';
    renderSimilarSearchResults();
    renderSimilarSeeds();
  }

  function removeSimilarSeed(index) {
    if (!Number.isInteger(index) || index < 0 || index >= similarSeeds.length) return;
    similarSeeds.splice(index, 1);
    renderSimilarSeeds();
    renderSimilarSearchResults();
  }

  function renderSimilarTracks() {
    const el = document.getElementById('similarResult');
    if (!el) return;
    if (!similarTracks.length) {
      el.className = 'alert alert-warning small py-2';
      el.innerHTML = '<i class="bi bi-exclamation-triangle me-1"></i>No similar tracks found in the library for those seeds.';
      return;
    }
    el.className = 'small';
    el.innerHTML = `
      <div class="d-flex justify-content-between align-items-center mb-2">
        <span class="fw-semibold">${esc(String(similarTracks.length))} similar track(s) found</span>
        <span class="text-muted">Preview — seed-balanced similarity</span>
      </div>
      <div class="table-responsive" style="max-height: 220px; overflow-y: auto;">
        <table class="table table-sm table-hover align-middle mb-0">
          <thead><tr><th>#</th><th>Track</th><th>Artist</th><th>Match</th></tr></thead>
          <tbody>
            ${similarTracks.map((track, index) => `
              <tr>
                <td class="text-muted">${index + 1}</td>
                <td class="text-truncate" style="max-width:220px;" title="${esc(track.title)}">${esc(track.title)}</td>
                <td class="text-truncate" style="max-width:150px;" title="${esc(track.artist)}">${esc(track.artist)}</td>
                <td class="text-muted small">${esc(track.matched_seed_title || '')}</td>
              </tr>`).join('')}
          </tbody>
        </table>
      </div>`;
  }

  async function buildSimilarTracks() {
    if (!similarSeeds.length) {
      showAlert('Search for and select at least one seed song first.', true);
      return;
    }
    const btn = document.getElementById('similarBuildBtn');
    const resultEl = document.getElementById('similarResult');
    const createBtn = document.getElementById('similarCreateBtn');
    const limit = Math.max(5, Math.min(
      parseInt(document.getElementById('similarTrackLimit').value, 10) || 30, 100
    ));
    const mixModeEl = document.getElementById('similarMixMode');
    const mixMode = mixModeEl ? mixModeEl.value : 'discovery';
    if (resultEl) {
      resultEl.className = 'alert alert-info small py-2';
      resultEl.innerHTML = '<i class="bi bi-hourglass-split me-1"></i>Comparing tracks in your library…';
      resultEl.classList.remove('d-none');
    }
    if (createBtn) createBtn.disabled = true;
    return global.buttonState.withBusy(btn, 'Finding…', async () => {
      try {
        const data = await global.api.postJson('/api/playlists/similar-tracks', {
          seed_ids: similarSeeds.map((seed) => seed.id),
          limit,
          mix_mode: mixMode,
        }, { timeoutMs: 60000 });
        similarTracks = data.tracks || [];
        renderSimilarTracks();
        if (createBtn) createBtn.disabled = similarTracks.length === 0;
      } catch (error) {
        console.error('buildSimilarTracks:', error);
        similarTracks = [];
        if (resultEl) {
          resultEl.className = 'alert alert-danger small py-2';
          resultEl.innerHTML = `<i class="bi bi-exclamation-triangle me-1"></i>${esc(error.message || 'Could not find similar tracks')}`;
        }
      }
    });
  }

  async function createSimilarPlaylist() {
    if (!similarTracks.length) {
      showAlert('Find similar tracks first.', true);
      return;
    }
    const name = document.getElementById('similarPlaylistName').value.trim() || 'Similar Tracks Mix';
    const btn = document.getElementById('similarCreateBtn');
    return global.buttonState.withBusy(btn, 'Creating…', async () => {
      try {
        const data = await global.api.postJson('/api/playlist/create', {
          playlist_name: name,
          playlist_description: `Similar tracks based on ${similarSeeds.length} seed song(s)`,
          matched_tracks: similarTracks,
          format: 'm3u',
        });
        showAlert(`Playlist "${name}" created with ${data.track_count || similarTracks.length} similar track(s)`, false);
        const modalEl = document.getElementById('similarTracksModal');
        if (modalEl && global.modal) global.modal.hide(modalEl);
        await loadPlaylists();
      } catch (error) {
        console.error('createSimilarPlaylist:', error);
        showAlert(error.message || 'Failed to create playlist', true);
      }
    });
  }

  // ── Generator (Last.fm / ListenBrainz recommendations) ──────────────────

  function openGeneratorModal() {
    const result = document.getElementById('genResult');
    result.classList.add('d-none');
    result.innerHTML = '';

    const modalEl = document.getElementById('generatorModal');
    if (modalEl && global.modal) global.modal.show(modalEl);
    document.getElementById('genName').focus();
  }

  async function submitGenerator() {
    const btn = document.getElementById('genSubmitBtn');
    const resultEl = document.getElementById('genResult');
    const name = document.getElementById('genName').value.trim() || 'Recommended Mix';
    const limit = Math.max(1, Math.min(
      parseInt(document.getElementById('genLimit').value, 10) || 12, 25
    ));

    resultEl.classList.remove('d-none');
    resultEl.className = 'alert alert-info small py-2';
    resultEl.innerHTML =
      '<i class="bi bi-hourglass-split me-1"></i>Fetching recommendations — this can take a minute (API rate limits).';

    return global.buttonState.withBusy(btn, 'Generating…', async () => {
      try {
        // Recommendation generation hits external APIs with rate limits;
        // the default 30s timeout is not enough.
        const data = await global.api.postJson('/api/playlists/generate/recommendations', {
          source: document.getElementById('genSource').value,
          name,
          limit,
        }, { timeoutMs: 180000 });

        const queuedNote = data.queued_failed > 0
          ? ` <span class="text-danger">(${esc(String(data.queued_failed))} failed to queue)</span>`
          : '';
        const pathNote = data.playlist_path
          ? ` (<code>${esc(String(data.playlist_path).split('/').pop())}</code>)`
          : '';

        resultEl.className = 'alert alert-success small py-2';
        resultEl.innerHTML =
          '<i class="bi bi-check-circle me-1"></i>' +
          `Playlist "<strong>${esc(data.playlist_name)}</strong>" ready — ` +
          `<strong>${esc(String(data.added_now))}</strong> track(s) from the library${pathNote}` +
          ` · <strong>${esc(String(data.queued_ok))}</strong> missing track(s) queued to Soulseek${queuedNote}.`;

        const modalEl = document.getElementById('generatorModal');
        if (modalEl && global.modal) global.modal.hide(modalEl);
        await loadPlaylists();
      } catch (error) {
        resultEl.className = 'alert alert-danger small py-2';
        resultEl.innerHTML =
          `<i class="bi bi-exclamation-triangle me-1"></i>${esc(error.message)}`;
      }
    });
  }

  // ── Export (zip download with progress) ─────────────────────────────────

  function exportShowError(message) {
    const errorEl = document.getElementById('exportError');
    if (errorEl) {
      errorEl.textContent = message;
      errorEl.classList.remove('d-none');
    }
    document.getElementById('exportProgressWrap')?.classList.add('d-none');
    document.getElementById('exportDoneWrap')?.classList.add('d-none');
    stopExportPoll();
  }

  function setExportProgress(percent, text) {
    const bar = document.getElementById('exportProgressBar');
    const pct = Math.max(0, Math.min(100, Math.round(percent)));
    if (bar) {
      bar.style.width = pct + '%';
      bar.textContent = pct + '%';
    }
    const textEl = document.getElementById('exportProgressText');
    if (textEl) textEl.textContent = text;
  }

  function stopExportPoll() {
    if (exportPoller) {
      exportPoller.stop();
      exportPoller = null;
    }
  }

  function openExportModal(targetPlaylist) {
    const target = targetPlaylist || currentPlaylist;
    if (!target) {
      showAlert('Select a playlist first', true);
      return;
    }
    exportPlaylist = target;

    document.getElementById('exportInfo').textContent =
      `"${target.name}" — zipping the local audio files of its ` +
      `${target.track_count || 0} track(s), plus a .m3u playlist file. Missing files are skipped.`;
    document.getElementById('exportError').classList.add('d-none');
    document.getElementById('exportDoneWrap').classList.add('d-none');
    document.getElementById('exportProgressWrap').classList.remove('d-none');
    setExportProgress(0, 'Starting…');

    const modalEl = document.getElementById('exportPlaylistModal');
    if (modalEl && global.modal) global.modal.show(modalEl);
    startExport();
  }

  async function startExport() {
    if (!exportPlaylist) return;
    stopExportPoll();
    exportTransientRetries = 0;

    try {
      const data = await global.api.postJson('/api/playlists/export', {
        id: exportPlaylist.id,
        source: exportPlaylist.source,
        file_path: exportPlaylist.file_path || null,
      });

      if (data.status === 'error') {
        exportShowError(data.error || 'No local audio files found for this playlist');
        return;
      }

      exportJobId = data.job_id;
      pollExport();
    } catch (error) {
      exportShowError(error.message);
    }
  }

  function handleExportJob(job, ctx) {
    if (job.status === 'error') {
      exportShowError(job.error || 'Export failed');
      ctx.stop();
      return;
    }

    if (job.status === 'done') {
      const skippedCount = (job.skipped || []).length;
      setExportProgress(100,
        `Done — ${job.total} file(s) zipped${skippedCount ? `, ${skippedCount} skipped` : ''}`);

      const download = document.getElementById('exportDownloadLink');
      if (download) download.href = `/api/playlists/export/download/${exportJobId}`;

      const skipped = document.getElementById('exportSkippedNote');
      if (skipped) {
        if (skippedCount) {
          skipped.textContent = `${skippedCount} track(s) had no local file and were skipped.`;
          skipped.classList.remove('d-none');
        } else {
          skipped.classList.add('d-none');
        }
      }

      document.getElementById('exportProgressWrap').classList.add('d-none');
      document.getElementById('exportDoneWrap').classList.remove('d-none');
      ctx.stop();
      return;
    }

    const percent = job.total ? (job.done / job.total) * 100 : 0;
    setExportProgress(percent, job.current ? `Zipping: ${job.current}` : 'Preparing…');
    exportTransientRetries = 0;
  }

  function pollExport() {
    if (!exportJobId) return;
    stopExportPoll();

    // Bounded: the old version rescheduled itself indefinitely, capping only
    // transient failures. A job stuck on "running" polled forever.
    exportPoller = global.poller.create({
      interval: EXPORT_POLL_MS,
      maxAttempts: EXPORT_MAX_POLLS,
      pauseWhenHidden: false,   // the zip must finish even in a background tab
      onTick: async (ctx) => {
        const job = await global.api.getJson(
          `/api/playlists/export/status/${encodeURIComponent(exportJobId)}`
        );
        handleExportJob(job, ctx);
      },
      onError: () => {
        exportTransientRetries += 1;
        if (exportTransientRetries >= EXPORT_MAX_TRANSIENT_RETRIES) {
          exportShowError('Export job became unavailable — please try again.');
        }
      },
      onTimeout: () => exportShowError('Export timed out — please try again.'),
    });
    exportPoller.start();
  }

  function downloadSelectedPlaylist() {
    const selected = selectedPlaylists();
    if (selected.length !== 1) {
      showAlert('Select exactly one playlist to download as a ZIP file', true);
      return;
    }
    openExportModal(selected[0]);
  }

  // ── CSV import ──────────────────────────────────────────────────────────

  function openCsvImportModal() {
    document.getElementById('csvImportForm').reset();
    document.getElementById('csvImportStatus').textContent = '';
    document.getElementById('csvImportResult').classList.add('d-none');
    csvImportData = null;

    const modalEl = document.getElementById('csvImportModal');
    if (modalEl && global.modal) global.modal.show(modalEl);
  }

  async function submitCsvImport(event) {
    event.preventDefault();

    const fileInput = document.getElementById('csvImportFile');
    const name = document.getElementById('csvImportName').value.trim();
    if (!fileInput.files.length || !name) {
      showAlert('Please select a CSV file and enter a playlist name', true);
      return;
    }

    const statusEl = document.getElementById('csvImportStatus');
    const submitBtn = document.getElementById('csvImportSubmitBtn');
    statusEl.textContent = 'Importing and matching tracks…';
    statusEl.className = 'mb-2 small text-secondary';

    return global.buttonState.withBusy(submitBtn, 'Importing…', async () => {
      try {
        const formData = new FormData();
        formData.append('file', fileInput.files[0]);
        formData.append('playlist_name', name);
        formData.append('playlist_description', '');

        // FormData must not carry an explicit Content-Type — the browser
        // sets the multipart boundary.
        const response = await fetch('/api/playlist/import/csv', {
          method: 'POST',
          body: formData,
        });
        const data = await global.api.parseJsonResponse(response, 'CSV import');

        csvImportData = data;
        const matched = (data.matched_tracks || []).length;
        const missing = (data.missing_tracks || []).length;
        const total = matched + missing;
        const coverage = total > 0 ? Math.round((matched / total) * 100) : 0;

        document.getElementById('csvImportMatched').textContent = `${matched} matched`;
        document.getElementById('csvImportMissing').textContent = `${missing} missing`;
        document.getElementById('csvImportCoverage').textContent =
          `${total} track(s) · ${coverage}% in library`;
        document.getElementById('csvImportCreateBtn').disabled = matched === 0;
        document.getElementById('csvImportResult').classList.remove('d-none');

        statusEl.textContent = 'Import complete';
        statusEl.className = 'mb-2 small text-success';
      } catch (error) {
        console.error('submitCsvImport:', error);
        statusEl.textContent = error.message;
        statusEl.className = 'mb-2 small text-danger';
      }
    });
  }

  async function createPlaylistFromImport() {
    if (!csvImportData) return;

    const name = document.getElementById('csvImportName').value.trim();
    const btn = document.getElementById('csvImportCreateBtn');

    return global.buttonState.withBusy(btn, 'Creating…', async () => {
      try {
        const data = await global.api.postJson('/api/playlist/create', {
          playlist_name: name,
          playlist_description: '',
          matched_tracks: csvImportData.matched_tracks || [],
          format: 'm3u',
        });

        showAlert(`Playlist "${name}" created with ${data.track_count} track(s)`, false);

        const modalEl = document.getElementById('csvImportModal');
        if (modalEl && global.modal) global.modal.hide(modalEl);
        await loadPlaylists();
      } catch (error) {
        console.error('createPlaylistFromImport:', error);
        showAlert(error.message || 'Failed to create playlist', true);
      }
    });
  }

  // ── Manual playlist rules ───────────────────────────────────────────────

  function confirmRuleAction(message) {
    if (global.ui && global.ui.confirm) {
      try {
        return Promise.resolve(global.ui.confirm({ message }));
      } catch (_error) {
        return Promise.resolve(false);
      }
    }
    return Promise.resolve(global.confirm(message));
  }

  function ruleSummary(rule) {
    const r = rule.rules || {};
    const bits = [];
    if (r.genres && r.genres.length) {
      bits.push(`Genres: ${r.genres.join(r.genre_match === 'all' ? ' + ' : ' / ')}`);
    }
    if (r.min_stars) bits.push(`>= ${r.min_stars}★`);
    if (r.countries && r.countries.length) bits.push(`Country: ${r.countries.join(' / ')}`);
    if (r.cover_mode === 'only') bits.push('Covers only');
    else if (r.cover_mode === 'exclude') bits.push('No covers');
    if (r.live_mode === 'studio') bits.push('Studio only');
    else if (r.live_mode === 'live') bits.push('Live only');
    if (r.acoustic_mode === 'only') bits.push('Acoustic only');
    else if (r.acoustic_mode === 'exclude') bits.push('No acoustic');
    if (r.remix_mode === 'only') bits.push('Remixes only');
    else if (r.remix_mode === 'exclude') bits.push('No remixes');
    if (r.moods && r.moods.length) bits.push(`Mood: ${r.moods.join(' / ')}`);
    if (r.mood_min_confidence) bits.push(`Mood confidence >= ${r.mood_min_confidence}`);
    if (r.bpm_min != null || r.bpm_max != null) {
      bits.push(`BPM ${r.bpm_min != null ? r.bpm_min : '…'}-${r.bpm_max != null ? r.bpm_max : '…'}`);
    }
    if (r.danceability_min != null || r.danceability_max != null) {
      bits.push(`Dance ${r.danceability_min != null ? r.danceability_min : '…'}-${r.danceability_max != null ? r.danceability_max : '…'}`);
    }
    if (r.year_from) bits.push(`From ${r.year_from}`);
    if (r.year_to) bits.push(`To ${r.year_to}`);
    const weighted = Object.entries(r.priorities || {})
      .filter(([, value]) => ['high', 'normal', 'low'].includes(value));
    if (weighted.length) {
      bits.push('Priority: ' + weighted.map(([key, value]) => `${RULE_PRIORITY_LABELS[key] || key} ${value}`).join(', '));
    }
    if (r.limit) bits.push(`${r.limit} max`);
    return bits.length ? bits.join(' · ') : 'Any library track';
  }

  function renderManualRules() {
    const container = document.getElementById('manualRulesList');
    if (!container) return;
    if (!manualRules.length) {
      container.innerHTML = '<p class="text-muted small mb-0 px-1">No manual rules yet. Create one to generate a playlist from your library.</p>';
      return;
    }
    container.innerHTML = manualRules.map((rule) => {
      const status = rule.last_generated_at
        ? `Last generated: ${rule.last_track_count || 0} track(s)`
        : 'Not generated yet';
      const badge = rule.enabled === false
        ? '<span class="badge bg-secondary ms-1">Disabled</span>'
        : '<span class="badge bg-success-subtle text-success-emphasis ms-1">Enabled</span>';
      const error = rule.last_error
        ? `<div class="small text-danger">${esc(rule.last_error)}</div>`
        : '';
      return `
        <div class="border rounded p-2 d-flex justify-content-between align-items-center gap-2 flex-wrap">
          <div style="min-width:220px; flex:1 1 300px;">
            <div class="fw-semibold"><i class="bi bi-list-check text-info"></i> ${esc(rule.name)}${badge}</div>
            <div class="small text-muted">${esc(ruleSummary(rule))}</div>
            <div class="small text-muted">${esc(status)}</div>
            ${error}
          </div>
          <div class="d-flex gap-1 flex-wrap">
            <button type="button" class="btn btn-sm btn-outline-success" data-action="rules-run" data-rule-id="${esc(rule.id)}" title="Generate and sync this playlist">
              <i class="bi bi-play-fill"></i> Run
            </button>
            <button type="button" class="btn btn-sm btn-outline-primary" data-action="rules-edit" data-rule-id="${esc(rule.id)}" title="Edit rule">
              <i class="bi bi-pencil"></i>
            </button>
            <button type="button" class="btn btn-sm btn-outline-danger" data-action="rules-delete" data-rule-id="${esc(rule.id)}" title="Delete rule">
              <i class="bi bi-trash"></i>
            </button>
          </div>
        </div>`;
    }).join('');
  }

  function fillRuleMultiSelect(select, items, selectedValues) {
    if (!select) return;
    const selected = new Set((selectedValues || []).map((v) => String(v).toLowerCase()));
    select.innerHTML = (items || []).map((item) => (
      `<option value="${esc(item)}"${selected.has(String(item).toLowerCase()) ? ' selected' : ''}>${esc(item)}</option>`
    )).join('');
  }

  function populateRuleSelects(rule) {
    const r = (rule && rule.rules) || {};
    fillRuleMultiSelect(
      document.getElementById('ruleGenres'),
      ruleOptions.genres || [],
      r.genres || []
    );
    fillRuleMultiSelect(
      document.getElementById('ruleCountries'),
      ruleOptions.countries || [],
      r.countries || []
    );
    fillRuleMultiSelect(
      document.getElementById('ruleMoods'),
      ruleOptions.moods || [],
      r.moods || []
    );
    for (const [value, fieldId] of [['genres', 'ruleGenres'], ['moods', 'ruleMoods']]) {
      const select = document.getElementById(fieldId);
      if (!select || !rule) continue;
      for (const selectedValue of (r[value] || [])) {
        if (!Array.from(select.options).some((o) => o.value.toLowerCase() === String(selectedValue).toLowerCase())) {
          const opt = document.createElement('option');
          opt.value = selectedValue;
          opt.textContent = selectedValue;
          opt.selected = true;
          select.appendChild(opt);
        }
      }
    }
  }

  async function loadManualRules() {
    const container = document.getElementById('manualRulesList');
    let rulesData;
    try {
      rulesData = await global.api.getJson('/api/playlist-rules');
    } catch (error) {
      console.error('loadManualRules:', error);
      if (container) {
        container.innerHTML = `<p class="text-danger small mb-0 px-1">Could not load manual rules: ${esc(error.message || 'request failed')}</p>`;
      }
      return;
    }
    manualRules = rulesData.rules || [];
    renderManualRules();
    try {
      const optionsData = await global.api.getJson('/api/playlist-rules/options');
      if (optionsData && !optionsData.error) ruleOptions = optionsData;
    } catch (error) {
      console.warn('loadManualRules options:', error);
    }
  }

  function openManualRuleModal(ruleId) {
    const rule = ruleId ? manualRules.find((item) => item.id === ruleId) : null;
    const r = (rule && rule.rules) || {};
    document.getElementById('ruleId').value = rule ? rule.id : '';
    document.getElementById('ruleName').value = rule ? rule.name : '';
    document.getElementById('ruleEnabled').checked = rule ? rule.enabled !== false : true;
    document.getElementById('ruleGenreMatch').value = r.genre_match || 'any';
    document.getElementById('ruleMinStars').value = String(r.min_stars != null ? r.min_stars : 4);
    document.getElementById('ruleCoverMode').value = r.cover_mode || 'any';
    document.getElementById('ruleLiveMode').value = r.live_mode || 'any';
    document.getElementById('ruleAcousticMode').value = r.acoustic_mode || 'any';
    document.getElementById('ruleRemixMode').value = r.remix_mode || 'any';
    document.getElementById('ruleMoodMinConfidence').value =
      r.mood_min_confidence != null ? r.mood_min_confidence : '';
    document.getElementById('ruleBpmMin').value = r.bpm_min != null ? r.bpm_min : '';
    document.getElementById('ruleBpmMax').value = r.bpm_max != null ? r.bpm_max : '';
    document.getElementById('ruleDanceMin').value = r.danceability_min != null ? r.danceability_min : '';
    document.getElementById('ruleDanceMax').value = r.danceability_max != null ? r.danceability_max : '';
    document.getElementById('ruleYearFrom').value = r.year_from || '';
    document.getElementById('ruleYearTo').value = r.year_to || '';
    document.getElementById('ruleLimit').value = r.limit != null ? r.limit : 100;
    document.getElementById('ruleSort').value = r.sort || 'popularity';
    document.getElementById('ruleIncludeExcluded').checked = Boolean(r.include_excluded);
    document.getElementById('ruleYearFrom').placeholder =
      ruleOptions.year_min ? `e.g., ${ruleOptions.year_min}` : 'e.g., 2000';
    document.getElementById('ruleYearTo').placeholder =
      ruleOptions.year_max ? `e.g., ${ruleOptions.year_max}` : 'Leave blank for after';
    document.getElementById('ruleBpmMin').placeholder =
      ruleOptions.bpm_min != null ? `e.g., ${Math.round(ruleOptions.bpm_min)}` : 'e.g., 80';
    document.getElementById('ruleBpmMax').placeholder =
      ruleOptions.bpm_max != null ? `e.g., ${Math.round(ruleOptions.bpm_max)}` : 'e.g., 140';
    document.getElementById('ruleDanceMin').placeholder =
      ruleOptions.danceability_min != null ? `e.g., ${ruleOptions.danceability_min}` : '0.00';
    document.getElementById('ruleDanceMax').placeholder =
      ruleOptions.danceability_max != null ? `e.g., ${ruleOptions.danceability_max}` : '1.00';
    for (const [criterion, fieldId] of Object.entries(RULE_PRIORITY_FIELDS)) {
      const el = document.getElementById(fieldId);
      if (el) el.value = (r.priorities && r.priorities[criterion]) || 'must';
    }
    populateRuleSelects(rule);
    const modalEl = document.getElementById('manualRuleModal');
    if (modalEl && global.modal) global.modal.show(modalEl);
    document.getElementById('ruleName').focus();
  }

  function optionalNumber(id) {
    const raw = (document.getElementById(id).value || '').trim();
    if (!raw) return null;
    const value = Number(raw);
    return Number.isFinite(value) ? value : null;
  }

  function collectManualRule() {
    const yearFromRaw = document.getElementById('ruleYearFrom').value.trim();
    const yearToRaw = document.getElementById('ruleYearTo').value.trim();
    const priorities = {};
    for (const [criterion, fieldId] of Object.entries(RULE_PRIORITY_FIELDS)) {
      priorities[criterion] = document.getElementById(fieldId).value || 'must';
    }
    return {
      id: document.getElementById('ruleId').value.trim(),
      name: document.getElementById('ruleName').value.trim(),
      enabled: document.getElementById('ruleEnabled').checked,
      rules: {
        genres: Array.from(document.getElementById('ruleGenres').selectedOptions).map((o) => o.value),
        genre_match: document.getElementById('ruleGenreMatch').value,
        min_stars: parseInt(document.getElementById('ruleMinStars').value, 10) || 0,
        countries: Array.from(document.getElementById('ruleCountries').selectedOptions).map((o) => o.value),
        cover_mode: document.getElementById('ruleCoverMode').value,
        live_mode: document.getElementById('ruleLiveMode').value,
        moods: Array.from(document.getElementById('ruleMoods').selectedOptions).map((o) => o.value),
        mood_min_confidence: optionalNumber('ruleMoodMinConfidence') || 0,
        bpm_min: optionalNumber('ruleBpmMin'),
        bpm_max: optionalNumber('ruleBpmMax'),
        danceability_min: optionalNumber('ruleDanceMin'),
        danceability_max: optionalNumber('ruleDanceMax'),
        acoustic_mode: document.getElementById('ruleAcousticMode').value,
        remix_mode: document.getElementById('ruleRemixMode').value,
        year_from: yearFromRaw ? parseInt(yearFromRaw, 10) : null,
        year_to: yearToRaw ? parseInt(yearToRaw, 10) : null,
        limit: Math.max(0, parseInt(document.getElementById('ruleLimit').value, 10) || 0),
        sort: document.getElementById('ruleSort').value,
        include_excluded: document.getElementById('ruleIncludeExcluded').checked,
        priorities,
      },
    };
  }

  async function saveManualRule(btn) {
    const payload = collectManualRule();
    if (!payload.name) {
      showAlert('Playlist name is required', true);
      return;
    }
    return global.buttonState.withBusy(btn, 'Saving…', async () => {
      try {
        await global.api.postJson('/api/playlist-rules/save', payload);
        const modalEl = document.getElementById('manualRuleModal');
        if (modalEl && global.modal) global.modal.hide(modalEl);
        showAlert(`Saved rule "${payload.name}"`, false);
        await loadManualRules();
      } catch (error) {
        console.error('saveManualRule:', error);
        showAlert(error.message || 'Could not save rule', true);
      }
    });
  }

  async function runManualRule(ruleId, btn) {
    const rule = manualRules.find((item) => item.id === ruleId);
    return global.buttonState.withBusy(btn, 'Running…', async () => {
      try {
        const result = await global.api.postJson('/api/playlist-rules/run', { id: ruleId }, { timeoutMs: 120000 });
        const note = result.sync
          ? (result.sync.unchanged ? 'already up to date' : (result.sync.created ? 'created' : (result.sync.updated ? 'updated' : 'synced')))
          : (result.preview_only ? 'preview only (Navidrome not configured)' : 'synced');
        showAlert(`"${result.name || (rule && rule.name) || 'Rule'}" generated ${result.track_count || 0} track(s) — ${note}.`, false);
        await loadManualRules();
        await loadPlaylists();
      } catch (error) {
        console.error('runManualRule:', error);
        showAlert(error.message || 'Rule generation failed', true);
      }
    });
  }

  async function deleteManualRule(ruleId, btn) {
    const rule = manualRules.find((item) => item.id === ruleId);
    const ok = await confirmRuleAction(`Delete rule "${(rule && rule.name) || ''}"? The existing playlist is kept.`);
    if (!ok) return;
    return global.buttonState.withBusy(btn, 'Deleting…', async () => {
      try {
        await global.api.postJson('/api/playlist-rules/delete', { id: ruleId });
        showAlert(`Deleted rule "${(rule && rule.name) || ''}"`, false);
        await loadManualRules();
      } catch (error) {
        console.error('deleteManualRule:', error);
        showAlert(error.message || 'Could not delete rule', true);
      }
    });
  }

  async function resyncAllManualRules(btn) {
    const ok = await confirmRuleAction('Regenerate and sync every enabled manual rule playlist to Navidrome?');
    if (!ok) return;
    return global.buttonState.withBusy(btn, 'Resyncing…', async () => {
      try {
        const data = await global.api.postJson('/api/playlist-rules/resync-all', {}, { timeoutMs: 300000 });
        showAlert(
          `Resync complete: ${data.synced || 0} synced, ${data.skipped || 0} skipped, ${data.failed || 0} failed.`,
          Boolean(data.failed)
        );
        await loadManualRules();
        await loadPlaylists();
      } catch (error) {
        console.error('resyncAllManualRules:', error);
        showAlert(error.message || 'Rule resync failed', true);
      }
    });
  }

  async function rebuildManagedPlaylists() {
    const ok = await confirmRuleAction('Rebuild all Popularr-managed playlists from the database? This runs in the background.');
    if (!ok) return;
    try {
      const data = await global.api.postJson('/api/playlists/rebuild-all', {});
      showAlert(data.message || 'Global playlist rebuild started', false);
    } catch (error) {
      console.error('rebuildManagedPlaylists:', error);
      showAlert(error.message || 'Could not start managed playlist rebuild', true);
    }
  }

  async function backfillTrackCountries(btn) {
    return global.buttonState.withBusy(btn, 'Filling…', async () => {
      try {
        const data = await global.api.postJson('/api/playlist-rules/backfill-countries', {});
        showAlert(
          `Updated country for ${data.updated || 0} track(s).` +
            (data.missing_artists ? ` ${data.missing_artists} artist(s) still need a country.` : ''),
          false
        );
        await loadManualRules();
      } catch (error) {
        console.error('backfillTrackCountries:', error);
        showAlert(error.message || 'Country backfill failed', true);
      }
    });
  }

  async function deleteSelectedNavidromePlaylists(btn) {
    if (!navidromeManageMode) return;
    const checked = selectedPlaylists();
    if (!checked.length) {
      showAlert('Select at least one playlist to delete', true);
      return;
    }
    const ok = await confirmRuleAction(`Delete ${checked.length} selected playlist(s)? This removes them from Navidrome or the local Playlists folder and cannot be undone.`);
    if (!ok) return;
    return global.buttonState.withBusy(btn, 'Deleting…', async () => {
      try {
        const navPlaylists = checked.filter((p) => p.source === 'navidrome');
        const filePlaylists = checked.filter((p) => p.source === 'file');
        let failed = 0;
        if (navPlaylists.length) {
          const result = await global.api.postJson('/api/navidrome/playlists/bulk-delete', {
            playlist_ids: navPlaylists.map((p) => p.id),
          }, { timeoutMs: 120000 });
          failed += Number(result.failed || 0);
        }
        for (const playlist of filePlaylists) {
          try {
            await global.api.postJson('/api/playlists/delete', {
              source: playlist.source,
              id: playlist.id,
              file_path: playlist.file_path || null,
            });
          } catch (_error) {
            failed += 1;
          }
        }
        selectedPlaylistKeys.clear();
        navidromeManageMode = false;
        showAlert(
          `Deleted ${checked.length - failed} playlist(s)` + (failed ? `; ${failed} failed.` : '.'),
          failed > 0
        );
        await loadPlaylists();
        await loadManualRules();
      } catch (error) {
        console.error('deleteSelectedNavidromePlaylists:', error);
        showAlert(error.message || 'Bulk delete failed', true);
      }
    });
  }

  // ── Init ────────────────────────────────────────────────────────────────

  // Re-render tracks and sync panels when crossing the responsive breakpoint.
  compactView.addEventListener('change', () => {
    if (currentPlaylist) renderTracks(currentTracks);
    syncPlaylistPanels();
  });

  let playlistResizeTimer = null;
  global.addEventListener('resize', () => {
    if (playlistResizeTimer) clearTimeout(playlistResizeTimer);
    playlistResizeTimer = setTimeout(syncPlaylistPanels, 80);
  });

  document.addEventListener('DOMContentLoaded', function () {
    bindActions();
    syncPlaylistPanels();
    loadPlaylists();
    loadManualRules();

    const exportModal = document.getElementById('exportPlaylistModal');
    if (exportModal) {
      exportModal.addEventListener('hidden.bs.modal', stopExportPoll);
    }
  });

  global.playlistsIndex = {
    loadPlaylists,
    selectPlaylist,
    applyPlaylistFilter,
    formatDuration,
    regenerateCover,
  };

  // ── Markup binding ──────────────────────────────────────────────────────
  //
  // templates/Playlists/index.html carries no inline JavaScript: its controls
  // are `data-action` buttons (plus one data-playlist-filter input and the
  // #csvImportForm submit) resolved through the single listener below.
  //
  // These were 13 separate window globals — loadPlaylists, showPlaylistList,
  // copyPath, openRenameModal, submitRename, openDeleteModal, submitDelete,
  // openGeneratorModal, submitGenerator, openExportModal, openCsvImportModal,
  // submitCsvImport, createPlaylistFromImport — each existing only so an
  // onclick attribute could reach it. They are still exported at the bottom of
  // this file for any external caller, but nothing in the template needs them.

  const ACTIONS = {
    'playlists-refresh': () => loadPlaylists(),
    'playlists-back': () => showPlaylistList(),
    'playlists-copy-path': () => copyPath(),
    'playlists-rename': () => openRenameModal(),
    'playlists-submit-rename': () => submitRename(),
    'playlists-delete': () => openDeleteModal(),
    'playlists-submit-delete': () => submitDelete(),
    'playlists-export': () => openExportModal(),
    'playlists-export-csv': (el) => exportCurrentTrackListCsv(el),
    'playlists-export-selected-csv': (el) => exportSelectedTrackListCsv(el),
    'playlists-download-selected': () => downloadSelectedPlaylist(),
    'playlists-clear-selection': () => clearPlaylistSelection(),
    'playlists-generate': () => openGeneratorModal(),
    'playlists-submit-generate': () => submitGenerator(),
    'playlists-similar-open': () => openSimilarModal(),
    'playlists-similar-add-seed': (el) => addSimilarSeed(Number(el.dataset.index)),
    'playlists-similar-remove-seed': (el) => removeSimilarSeed(Number(el.dataset.index)),
    'playlists-similar-build': () => buildSimilarTracks(),
    'playlists-similar-create': () => createSimilarPlaylist(),
    'playlists-import-csv': () => openCsvImportModal(),
    'playlists-create-from-import': () => createPlaylistFromImport(),
    'playlists-regenerate-cover': () => regenerateCover(),
    'playlists-upload-cover': () => {
      const input = document.getElementById('detailCoverFile');
      if (input) input.click();
    },
    'rules-new': () => openManualRuleModal(),
    'rules-edit': (el) => openManualRuleModal(el.dataset.ruleId || ''),
    'rules-save': (el) => saveManualRule(el),
    'rules-run': (el) => runManualRule(el.dataset.ruleId || '', el),
    'rules-delete': (el) => deleteManualRule(el.dataset.ruleId || '', el),
    'rules-resync-all': (el) => resyncAllManualRules(el),
    'playlists-rebuild-all': () => rebuildManagedPlaylists(),
    'rules-backfill-countries': (el) => backfillTrackCountries(el),
    'navidrome-manage': () => toggleNavidromeManageMode(),
    'navidrome-delete-selected': (el) => deleteSelectedNavidromePlaylists(el),
  };

  function bindActions() {
    document.addEventListener('click', (event) => {
      const el = event.target.closest ? event.target.closest('[data-action]') : null;
      if (!el) return;
      const handler = ACTIONS[el.getAttribute('data-action')];
      if (!handler) return;
      event.preventDefault();
      handler(el);
    });

    // The playlist filter was oninput="applyPlaylistFilter(this.value)".
    document.addEventListener('input', (event) => {
      if (event.target && event.target.matches && event.target.matches('[data-playlist-filter]')) {
        applyPlaylistFilter(event.target.value);
      }
      if (event.target && event.target.id === 'similarSeedSearch') {
        if (similarSearchTimer) clearTimeout(similarSearchTimer);
        similarSearchTimer = setTimeout(() => searchSimilarSeeds(event.target.value), 250);
      }
    });

    // The CSV import form was onsubmit="submitCsvImport(event)" — and it is
    // the only form on the page, so keying on the id is safe and explicit.
    const csvForm = document.getElementById('csvImportForm');
    if (csvForm) {
      csvForm.addEventListener('submit', (event) => submitCsvImport(event));
    }
    const coverFile = document.getElementById('detailCoverFile');
    if (coverFile) {
      coverFile.addEventListener('change', handleCoverFileSelected);
    }
  }

  // Legacy compatibility exports. This template no longer uses them (it is
  // data-action driven), but other modules and the older /playlists markup
  // reach for these names, so they stay.
  global.applyPlaylistFilter = applyPlaylistFilter;
  global.showPlaylistList = showPlaylistList;
  global.copyPath = copyPath;
  global.openRenameModal = openRenameModal;
  global.submitRename = submitRename;
  global.openDeleteModal = openDeleteModal;
  global.submitDelete = submitDelete;
  global.openGeneratorModal = openGeneratorModal;
  global.submitGenerator = submitGenerator;
  global.openExportModal = openExportModal;
  global.openCsvImportModal = openCsvImportModal;
  global.submitCsvImport = submitCsvImport;
  global.createPlaylistFromImport = createPlaylistFromImport;
  global.regenerateCover = regenerateCover;
})(window);

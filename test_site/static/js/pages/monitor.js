/* ==========================================================================
   static/js/pages/monitor.js
   Monitor page — unmatched folders, disk discovery, disk actions.

   Requires: utils/dom.js, utils/api.js, ui/toast.js, ui/confirm.js,
             ui/button-state.js, ui/status-badge.js
   Still relies on downloads.js for queue rendering (`loadQueueStatus`) and
   on the shared MusicBrainz search component (`openGlobalMbSearch`).

   ── REMOVED 2026-11-26: THE CSV INLINE IMPORT ─────────────────────────────
   This file carried a whole second CSV importer (csvSetProgress,
   csvInlineReset, buildCsvResultStats, csvInlineImport — ~140 lines) that
   targeted #csvInlineForm / #csvInlineFile / #csvInlineProgress and friends.
   NONE of those ids exist in the current tree; they survive only in
   old_system/templates/downloads_monitor.html. So the block was unreachable
   from every page, and the Playlists tab it was written for actually renders
   components/search/_playlists.html, whose form calls `importPlaylistFromCSV`
   from features/csv-import.js.

   That is the bug this removal closes: /downloads/monitor rendered the
   Playlist Downloads tab WITHOUT loading the three modules it needs
   (state/import-state.js, features/csv-import.js, pages/playlist.js), so the
   tab's upload button threw ReferenceError: importPlaylistFromCSV is not
   defined. The template now loads them; this file no longer pretends to
   import CSVs.

   ── CHANGES FROM THE PREVIOUS VERSION ─────────────────────────────────────
   1. `deleteAllEmptyFolders` SWALLOWED EVERY FAILURE.
          try { await fetchJsonOrThrow(...) } catch (e) {}
      An empty catch on a delete loop meant a folder that failed to delete
      was reported as pruned. It now counts failures and reports them.

   2. The delete loop also left `btn.disabled = true` if anything threw
      before the final assignment. Now ui/button-state.js, which restores in
      a `finally`.

   3. `escapeHtml` and `fetchJsonOrThrow` were borrowed from downloads.js.
      Now from utils/dom.js and utils/api.js, so this file no longer depends
      on downloads.js having parsed first.

   5. The upcoming-releases table built
          onclick="searchUpcomingReleaseFromEncoded('${encodeURIComponent(...)}')"
      URI-encoding does not escape a single quote, so an artist name
      containing one still terminated the attribute. Replaced with
      addEventListener + data attributes.

   6. Status badges now come from ui/status-badge.js rather than two
      hand-built `status-pill` strings.

   7. `alert()` → toast, `confirm()` → `await ui.confirm()`.
   ========================================================================== */

(function (global) {
  'use strict';

  const CSV_BATCH_SIZE = 10;

  /**
   * How often the Matched & Unmatched Folders section re-reads its folder list.
   *
   * The endpoint walks the downloads directory and reads tags out of every
   * audio file, so this is deliberately slower than the 10s queue poll beside
   * it.
   *
   * ⚠️ MUST STAY WELL ABOVE UNMATCHED_TIMEOUT_MS. It used to be 30 000 — exactly
   * the default request timeout — so on a slow (network-mounted) downloads root
   * every scan was abandoned at the 30 s mark and the next one began
   * immediately: the endpoint was under continuous load and the panel showed
   * "Request timed out after 30s" every time.
   */
  const UNMATCHED_REFRESH_MS = 60000;

  /**
   * Timeout for one folder scan.
   *
   * ⚠️ THE SERVICE BUDGET IS 20 s and it returns a partial list past that, so
   * 35 s is only reached when something is genuinely wrong. The default 30 s
   * sat below the point where the server itself gives up.
   */
  const UNMATCHED_TIMEOUT_MS = 35000;

  function esc(value) {
    return (global.escapeHtml || ((v) => String(v == null ? '' : v)))(value);
  }

  // ── Unmatched folders ───────────────────────────────────────────────────

  /** Empty folders from the last render, for the "Prune All" action. */
  let emptyFolders = [];

  /**
   * Poller for the Matched & Unmatched Folders section.
   *
   * ⚠️ THIS SECTION USED TO BE RENDERED EXACTLY ONCE, AT DOMContentLoaded.
   *
   * Nothing refreshed it afterwards. `download-queue.js` runs a 10s
   * queue poller on this page, but that poller only re-renders the QUEUE
   * lists — it never touched `#unmatchedFoldersList`. The only other
   * triggers were the section's own buttons.
   *
   * So the section went stale the moment the page finished loading, and the
   * reported symptom follows: the newly-discovered files "aren't always
   * active to select". A download finishing a few seconds after load, or a
   * scan run from another tab, left the panel showing the folder list as it
   * was at load time — or absent entirely, because the hide-when-empty branch
   * had already run and nothing ever re-evaluated it.
   *
   * The refresh is interval-based rather than pushed: only the folder DELETE
   * and CONFIRM actions emit a signal here, while files arriving from the
   * download processor do not announce themselves to this page.
   */
  let unmatchedPoller = null;

  /**
   * One refresh in flight at a time.
   *
   * The folder listing walks the downloads directory and reads tags out of
   * every audio file to derive artist/album, so a tick is NOT free — and
   * neither the confirm/delete handlers nor the poller may overlap it.
   */
  let unmatchedInFlight = false;
  let unmatchedPending = null;

  // ── Folder rows ────────────────────────────────────────────────────────
  //
  // Built through services/item-groups.js. That module was extracted FROM
  // this section and pages/download-queue.js's group rows, which had drifted
  // into two implementations of the same pattern — the completed queue list
  // had even ended up repeating its album actions on every track row. The
  // markup produced here is unchanged; only the source moved, so the
  // .unmatched-*-btn selectors that attachFolderActions binds still match.

  // ── Matched release details ─────────────────────────────────────────────
  //
  // The row's artist/album subtitle comes from the FILES' tags; the match is
  // a separate fact stored in folder_matches. Without this block a row could
  // say "Matched ✓" while showing only the folder's own tags — no sign of
  // WHICH release it was matched to. The tracklist is fetched on first open
  // (cache-first server side) so page load stays one request.
  const matchTracklistCache = Object.create(null);

  // ── Which of those release tracks does this folder actually HAVE? ─────────
  //
  // The expander lists the RELEASE's tracklist, so a folder holding 3 of 11
  // tracks read as "Matched album tracks (11)" with 11 indistinguishable rows —
  // the reported "it doesn't show which tracks have been matched from files".
  //
  // Matching is by NORMALISED EXACT title, never substring: the file
  // "01 - Enemies.flac" reduces to "enemies", which equals the release title
  // "Enemies"; a substring test would report "Die" as present because
  // "Dieter" contains it, which is worse than showing nothing.
  //
  // Keyed by the folder's path so a re-render (confirm/delete/queue refresh)
  // reuses it and a folder keeps its own answer even when two folders point at
  // the same release.
  const folderTrackKeys = Object.create(null);

  // ⭐ A FAITHFUL FOLD, NOT A SUFFIX/PREFIX GUESS.
  //
  // Reported: "The matching of tracks is not quite correct too for this
  // section, it's missing some tracks even though all are in the folder."
  // The old key only stripped ``01 - ``-style prefixes and lowercased, so a
  // file matched only when its FILENAME was almost the release title. This
  // folds the way the server does: basename + extension, disc/track prefixes,
  // typographic quotes/dashes, diacritics, ``&`` and other punctuation. It
  // stays a FOLDING function — membership below is exact, never ``includes``.
  function _normaliseTrackKey(value) {
    let text = String(value || '')
      .replace(/^.*[\\/]/, '')                       // ``files[].name`` is a relative PATH
      .replace(/\.[a-z0-9]{2,5}$/i, '')             // extension
      .replace(/^\s*\d{1,3}\s*[-–.—_]\s*\d{1,3}\s*[-–.—_ ]\s*/, '') // "1-03 " / "1.03 "
      .replace(/^\s*\d{1,3}\s*[-–.—_]\s*/, '')     // leading track number
      .replace(/\s*\(\d{3}\)$/, '')                // trailing bitrate
      .replace(/\s*\[\d{3}\]$/, '');               // trailing [320]
    // Decompose diacritics (Sich Öffnen → Sich Offnen) when the engine can.
    try {
      text = text.normalize('NFKD').replace(/[\u0300-\u036f]/g, '');
    } catch (_ignore) { /* no String.normalize */ }
    return text
      .replace(/[’‘]/g, "'")
      .replace(/[“”]/g, '"')
      .replace(/[–—]/g, '-')
      .replace(/&/g, ' ')
      .replace(/[^a-z0-9]+/gi, ' ')                // remaining punctuation → space
      .replace(/\s+/g, ' ')
      .trim()
      .toLowerCase();
  }

  /** Extra keys a file may be known by, beyond its single folded title. */
  function _trackKeyVariants(value) {
    const variants = Object.create(null);
    const raw = String(value || '');
    const add = (text) => {
      const key = _normaliseTrackKey(text);
      if (!key) return;
      variants[key] = true;
      // ``01 Song`` (track prefix with a SPACE) — an extra key only. Kept out
      // of _normaliseTrackKey so a title that genuinely starts with a number
      // ("28 Days") is not reduced to "days" on the release side.
      const bare = key.replace(/^\d{1,3}\s+/, '');
      if (bare && bare !== key) variants[bare] = true;
    };
    add(raw);
    // "Artist - Album - 03 - Title": the last " - " segment is track + title.
    const parts = raw.replace(/^.*[\\/]/, '').split(/\s+[-–—]\s+/);
    if (parts.length > 1) add(parts[parts.length - 1]);
    return Object.keys(variants);
  }

  function matchedTrackKeys(folder) {
    const keys = Object.create(null);
    const files = (folder && folder.files) || [];
    for (const file of files) {
      if (file && file.is_audio === false) continue; // ignore cover art etc.
      const nameKey = _normaliseTrackKey(file && file.name);
      if (nameKey) keys[nameKey] = true;
      for (const key of _trackKeyVariants(file && file.name)) keys[key] = true;
      // The payload already carries the tag; using it catches files named
      // ``01.flac`` or with an unrelated filename.
      if (file && file.title) {
        for (const key of _trackKeyVariants(file.title)) keys[key] = true;
      }
    }
    return keys;
  }

  function countMatched(titles, keys) {
    let matched = 0;
    for (const title of titles || []) {
      if (keys[_normaliseTrackKey(title)]) matched += 1;
    }
    return matched;
  }

  function trackListHtml(titles, keys) {
    const matched = countMatched(titles, keys);
    const rows = (titles || [])
      .map((title) => {
        const present = !!keys[_normaliseTrackKey(title)];
        return `<li class="${present ? 'text-success' : 'text-muted'}">`
          + `<i class="bi ${present ? 'bi-check2' : 'bi-dash'} me-1"></i>`
          + `${esc(title)}</li>`;
      })
      .join('');
    return {
      html: `<ol class="small ms-4 mb-0 mt-1">${rows}</ol>`,
      matched,
      total: (titles || []).length,
    };
  }

  function matchedReleaseHtml(folder) {
    const match = folder.match || null;
    const releaseId = (match && match.release_mbid) || folder.release_mbid || '';
    if (!releaseId) return '';

    const title = (match && match.release_title) || folder.album || 'Unknown release';
    const matchedArtist = (match && match.artist) || folder.artist || '';
    const year = (match && match.release_year) || '';
    const cached = matchTracklistCache[releaseId];
    const tracks = Array.isArray(cached) && cached.length ? cached : null;
    // The row is re-rendered often; keying by folder path keeps this cheap.
    if (folder.name) folderTrackKeys[folder.name] = matchedTrackKeys(folder);

    let body = '';
    let matchedLabel = '';
    if (tracks) {
      const list = trackListHtml(tracks, folderTrackKeys[folder.name] || Object.create(null));
      body = list.html;
      // "3/11" rather than a bare count: the number used to be the RELEASE's
      // size, so a partial folder claimed to have matched all of it.
      matchedLabel = ` (${list.matched}/${list.total} in this folder)`;
    } else if (cached === null) {
      body = '<div class="small text-muted mt-1">No tracklist found for this release.</div>';
    }

    return `
              <div class="small mt-1">
                <span class="badge bg-success me-1">Matched to</span>
                <strong>${esc(title)}</strong>${year ? ` (${esc(String(year))})` : ''}${matchedArtist ? ` <span class="text-muted">— ${esc(matchedArtist)}</span>` : ''}
                <span class="text-muted d-block" style="font-size:0.65rem; word-break:break-all;">${esc(releaseId)}</span>
              </div>
              <details class="mt-1 matched-tracklist" data-release-id="${esc(releaseId)}" data-folder-key="${esc(folder.name || '')}"${tracks ? ' open' : ''}>
                <summary class="small text-info" style="cursor:pointer;"><i class="bi bi-list-ul me-1"></i>${tracks ? `Matched album tracks${matchedLabel}` : 'Show matched album tracks'}</summary>
                <div class="matched-tracklist-body">${body}</div>
              </details>`;
  }

  /** Fill one matched folder's tracklist — cache-first, on first open. */
  async function loadMatchedTracklist(detailsEl) {
    const releaseId = detailsEl.getAttribute('data-release-id') || '';
    if (!releaseId) return;

    const render = () => {
      const cached = matchTracklistCache[releaseId];
      const body = detailsEl.querySelector('.matched-tracklist-body');
      const summary = detailsEl.querySelector('summary');
      if (!body) return;
      if (Array.isArray(cached) && cached.length) {
        const keys = folderTrackKeys[detailsEl.getAttribute('data-folder-key') || '']
          || Object.create(null);
        const list = trackListHtml(cached, keys);
        body.innerHTML = list.html;
        if (summary) {
          summary.innerHTML = `<i class="bi bi-list-ul me-1"></i>Matched album tracks`
            + ` (${list.matched}/${list.total} in this folder)`;
        }
      } else {
        body.innerHTML = '<div class="small text-muted mt-1">No tracklist found for this release.</div>';
      }
    };

    if (matchTracklistCache[releaseId] !== undefined) {
      render();
      return;
    }

    const body = detailsEl.querySelector('.matched-tracklist-body');
    if (body) body.innerHTML = '<div class="small text-muted mt-1">Loading tracks…</div>';
    try {
      const data = await global.api.getJson(
        `/api/downloads/folder/match-tracklist?release_mbid=${encodeURIComponent(releaseId)}`
      );
      matchTracklistCache[releaseId] = Array.isArray(data && data.tracklist)
        ? data.tracklist
        : null;
    } catch (error) {
      // Not cached — a later open retries instead of showing a dead end.
      console.error('[monitor] match tracklist load failed:', error);
      if (body) {
        body.innerHTML = '<div class="small text-warning mt-1">Could not load tracks — click to retry.</div>';
      }
      return;
    }
    render();
  }

  function bindMatchedTracklistToggles(listEl) {
    listEl.querySelectorAll('details.matched-tracklist').forEach((detailsEl) => {
      detailsEl.addEventListener('toggle', () => {
        // Remember the choice so a poll-driven re-render can restore it.
        const releaseId = detailsEl.getAttribute('data-release-id') || '';
        if (releaseId) {
          if (detailsEl.open) openTracklists.add(releaseId);
          else openTracklists.delete(releaseId);
        }
        if (detailsEl.open) loadMatchedTracklist(detailsEl);
      });
    });
  }

  /** After a fresh match, open and load that release's tracklist at once. */
  async function showMatchedTracklist(data) {
    const releaseId =
      (data && (data.release_mbid || (data.match && data.match.release_mbid))) || '';
    if (!releaseId) return;
    const details = Array.from(document.querySelectorAll('details.matched-tracklist')).find(
      (el) => el.getAttribute('data-release-id') === releaseId
    );
    if (!details) return;
    details.open = true;
    await loadMatchedTracklist(details);
  }

  function buildFolderActions(folder) {
    const pathData = {
      path: folder.name,
      artist: folder.artist || '',
      album: folder.album || '',
    };
    const isAssociated = !!(folder.match || folder.release_mbid);
    const buttons = [];

    if (isAssociated) {
      buttons.push(global.itemGroups.actionButton({
        className: 'btn-outline-warning unmatched-change-match-btn',
        icon: 'bi-arrow-repeat', label: 'Change Match', data: pathData,
      }));
      buttons.push(global.itemGroups.actionButton({
        className: 'btn-success unmatched-confirm-btn',
        icon: 'bi-check-lg', label: 'Confirm Match',
        data: { path: folder.name, mbid: folder.release_mbid || '' },
      }));
    } else {
      buttons.push(global.itemGroups.actionButton({
        className: 'btn-outline-primary unmatched-match-btn',
        icon: 'bi-search', label: 'Match', data: pathData,
      }));
    }

    buttons.push(global.itemGroups.actionButton({
      className: 'btn-outline-danger unmatched-delete-btn',
      icon: 'bi-trash3', label: 'Delete', data: { path: folder.name },
    }));

    return buttons.join('');
  }

  // ── Automatic MusicBrainz suggestion for album-sized folders ───────────
  //
  // Folders with more than 6 audio files that have no match get ONE lookup
  // each (cached by a change signature so the 60 s poll does not re-hit
  // MusicBrainz). Results are displayed inline with a "Use this match" button;
  // nothing is associated or moved until the user clicks.
  const FOLDER_SUGGESTION_CONCURRENCY = 2;
  const folderSuggestions = new Map();
  const folderSuggestionQueue = [];
  let folderSuggestionsInFlight = 0;

  function folderSuggestionSignature(folder) {
    const files = folder.files || [];
    const first = files.find((f) => f && f.is_audio) || {};
    return [
      folder.audio_count || 0,
      files.length,
      first.modified || '',
      folder.artist || '',
      folder.album || '',
    ].join('|');
  }

  function folderSuggestionHtml(folderName) {
    const entry = folderSuggestions.get(folderName);
    if (!entry) return '';
    if (entry.status === 'loading') {
      return '<div class="text-muted small mt-1">'
        + '<span class="spinner-border spinner-border-sm me-1"></span>'
        + 'Looking up a MusicBrainz match…</div>';
    }
    if (entry.status === 'error') return '';
    if (entry.status === 'none') {
      return '<div class="text-muted small mt-1">'
        + '<i class="bi bi-search me-1"></i>'
        + 'No confident MusicBrainz match found — use Match to search.</div>';
    }
    const rec = entry.data || {};
    const score = Math.round(Number(rec.score || 0) * 100);
    const label = [rec.artist, rec.title].filter(Boolean).join(' — ')
      || rec.title || 'release';
    return '<div class="alert alert-info py-1 px-2 mt-1 mb-0 small d-flex align-items-center gap-2 flex-wrap">'
      + '<i class="bi bi-stars"></i>'
      + `<span>Suggested: <strong>${esc(label)}</strong>`
      + (score ? ` <span class="text-muted">(${score}% match)</span>` : '')
      + '</span>'
      + '<button type="button" class="btn btn-sm btn-outline-success ms-auto folder-suggestion-apply"'
      + ` data-folder-path="${esc(folderName)}"`
      + ` data-release-mbid="${esc(rec.release_mbid || '')}">Use this match</button>`
      + '</div>';
  }

  function paintFolderSuggestion(folderName) {
    document.querySelectorAll('[data-folder-suggestion]').forEach((el) => {
      if (el.getAttribute('data-folder-suggestion') === folderName) {
        el.innerHTML = folderSuggestionHtml(folderName);
      }
    });
  }

  async function lookupFolderSuggestion(folder, signature) {
    try {
      const titles = (folder.files || [])
        .filter((f) => f && f.is_audio)
        .map((f) => String(f.title || f.name || '').trim())
        .filter(Boolean);
      const data = await global.api.postJson(
        `/api/downloads/folder/${encodeURIComponent(folder.name)}/auto-recommend`,
        {
          audio_count: folder.audio_count || 0,
          artist: folder.artist || '',
          album: folder.album || '',
          album_artist: folder.artist || '',
          track_titles: titles,
        },
        { timeoutMs: 90000 }
      );
      const rec = data && data.recommendation ? data.recommendation : null;
      folderSuggestions.set(folder.name, {
        status: rec ? 'ready' : 'none',
        signature,
        data: rec,
      });
    } catch (error) {
      console.error('[monitor] folder auto-recommend failed:', error);
      folderSuggestions.set(folder.name, { status: 'error', signature, data: null });
    }
    paintFolderSuggestion(folder.name);
  }

  function pumpFolderSuggestionQueue() {
    while (
      folderSuggestionsInFlight < FOLDER_SUGGESTION_CONCURRENCY
      && folderSuggestionQueue.length
    ) {
      const job = folderSuggestionQueue.shift();
      folderSuggestionsInFlight += 1;
      lookupFolderSuggestion(job.folder, job.signature)
        .catch(() => { /* lookupFolderSuggestion already records errors */ })
        .finally(() => {
          folderSuggestionsInFlight -= 1;
          pumpFolderSuggestionQueue();
        });
    }
  }

  function enqueueFolderSuggestions(folders) {
    (folders || []).forEach((folder) => {
      if (!folder || !(folder.audio_count > 6)) return;
      if (folder.match || folder.release_mbid) return;
      const signature = folderSuggestionSignature(folder);
      const cached = folderSuggestions.get(folder.name);
      // Keep a finished suggestion; retry a failed one; re-run when the folder
      // changed (count/mtime) or its tags improved.
      if (cached && cached.signature === signature && cached.status !== 'error') return;
      folderSuggestions.set(folder.name, { status: 'loading', signature, data: null });
      folderSuggestionQueue.push({ folder, signature });
    });
    pumpFolderSuggestionQueue();
  }

  function buildFolderRow(folder) {
    // ⭐ "In collection" outranks "Matched"/"N audio". A folder whose tracks are
    // already in the library is redundant: the cleanup pass will free it on its
    // next run (see auto_delete_imported_folders), so say why it is here rather
    // than leaving a bare "N audio" row that reappears every poll.
    let badge;
    if (folder.in_library) {
      badge = global.itemGroups.statusBadge('complete', { label: 'In collection' });
    } else if (folder.status === 'matched') {
      badge = global.itemGroups.statusBadge('complete', { label: 'Matched' });
    } else {
      badge = global.itemGroups.statusBadge('queued', { label: `${folder.audio_count || 0} audio` });
    }

    const libraryNote = folder.in_library && folder.audio_count
      ? `<div class="text-success small mt-1"><i class="bi bi-check2-circle me-1"></i>` +
        `${Number(folder.in_library_count) || folder.audio_count}/${folder.audio_count} ` +
        `track${folder.audio_count === 1 ? '' : 's'} already in your library — will be removed by cleanup</div>`
      : '';

    const showSuggestion = !folder.in_library && !folder.match
      && !folder.release_mbid && (folder.audio_count || 0) > 6;
    const suggestionHolder = showSuggestion
      ? `<div class="folder-suggestion" data-folder-suggestion="${esc(folder.name)}">`
        + folderSuggestionHtml(folder.name)
        + '</div>'
      : '';

    const subtitle = (folder.artist && folder.album
      ? `<div class="text-muted small mt-1">${esc(folder.artist)} — ${esc(folder.album)}</div>`
      : '')
      + libraryNote
      + suggestionHolder
      + matchedReleaseHtml(folder);

    return global.itemGroups.rowShell({
      align: 'start',
      // The action cluster wraps on this page because the labels are long
      // ("Change Match" / "Confirm Match") — hence the explicit class.
      actionsClass: 'd-flex flex-shrink-0 gap-1 flex-wrap justify-content-end',
      // ⚠️ `.folder-row-title`, NOT `text-truncate`.
      //
      // The cluster above is `flex-shrink-0` and the labels are long, so it
      // takes a large share of the row before the title column is measured —
      // and `text-truncate` forces ONE line, so a folder name was cut after a
      // dozen characters with the rest of the row empty. Two lines is enough to
      // show a realistic folder name in full. (The shared `rowShell` already
      // refuses to truncate a non-collapsible row for this reason; this page
      // was adding the class itself.)
      titleHtml:
        '<div class="folder-row-title">' +
        '<i class="bi bi-folder2 me-1 text-muted"></i>' +
        `<strong>${esc(folder.display_name || folder.name)}</strong>` +
        `<span class="ms-2">${badge}</span>` +
        '</div>',
      subtitleHtml: subtitle,
      actionsHtml: buildFolderActions(folder),
    });
  }

  /**
   * Release ids whose tracklist `<details>` the user has opened.
   *
   * A periodic refresh replaces `list.innerHTML`, which would slam shut a
   * tracklist somebody was reading — the same class of bug as a poller
   * collapsing an expanded queue row. Expansion is therefore remembered by
   * RELEASE id (not by DOM node, which does not survive the re-render) and
   * re-applied afterwards.
   */
  const openTracklists = new Set();

  async function renderUnmatchedFolders(options) {
    const section = document.getElementById('unmatchedFoldersSection');
    const list = document.getElementById('unmatchedFoldersList');
    const badge = document.getElementById('unmatchedFoldersBadge');
    if (!section || !list) return;

    // The poller fires while a confirm/delete handler may already be
    // refreshing. A POLL tick stands down when one is in flight — overlapping
    // requests can land out of order and repaint a stale list. An ACTION
    // (confirm, delete, prune) must never be dropped, so it waits for the
    // in-flight render and then runs: skipping it would leave the panel
    // showing a folder the user just deleted.
    if (unmatchedInFlight) {
      if (!(options && options.force)) return;
      if (unmatchedPending) await unmatchedPending.catch(() => {});
      if (unmatchedInFlight) return;
    }

    unmatchedInFlight = true;
    unmatchedPending = (async () => {
      try {
        const data = await global.api.getJson(
          '/api/downloads/unmatched-folders',
          { timeoutMs: UNMATCHED_TIMEOUT_MS }
        );

        // ⭐ A FAILED READ MUST NOT LOOK LIKE AN EMPTY LIBRARY.
        //
        // The route answers ``{"success": false, "error": "..."}`` when the
        // folder walk throws, and a transport failure throws at the call above.
        // Both used to fall into the same branch as "no folders": the card was
        // hidden and NOTHING was said, so "the albums under the downloads
        // directory are not showing" had no diagnostic anywhere on the page —
        // the only trace was a console line nobody sees.
        //
        // An error now leaves the card UP and states the reason, which is the
        // difference between "there is nothing here" and "I could not look".
        if (data && data.success === false) {
          section.style.display = 'block';
          emptyFolders = [];
          if (badge) badge.textContent = 'error';
          list.innerHTML =
            '<div class="list-group-item text-danger small">'
            + '<i class="bi bi-exclamation-triangle me-1"></i>'
            + 'Could not read the downloads folder: '
            + esc(String(data.error || 'unknown error'))
            + '</div>';
          honorFolderAnchor();
          return;
        }

        const folders = data.folders || [];

        // ⚠️ TAGS WERE ONLY PARTLY READ.
        //
        // The endpoint has a tag-reading budget so it can answer inside the
        // client's timeout (a full tag read of every file in every folder is
        // what made this fail with "Request timed out after 30s"). When the
        // budget runs out the remaining files are grouped from their NAMES, so
        // an artist/album here may be approximate. Say so rather than
        // presenting a guess as a tag-derived fact.
        const notice = document.getElementById('unmatchedFoldersNotice');
        if (notice) {
          // ⚠️ ``truncated`` is the WALK stopping, ``tags_truncated`` is the TAG
          // read stopping. They mean different things: the first says folders
          // are MISSING from this list, the second that some names came from
          // filenames. Reporting only the second let a partial list read as
          // "these are all your folders".
          const parts = [];
          if (data.truncated) {
            parts.push(
              '<div class="list-group-item small text-warning-emphasis bg-dark">'
              + '<i class="bi bi-exclamation-triangle me-1"></i>'
              + 'The folders scan ran out of time, so this list is PARTIAL — '
              + 'folders further down the tree are not shown. Refresh to retry.'
              + '</div>'
            );
          }
          if (data.tags_truncated) {
            parts.push(
              '<div class="list-group-item small text-warning-emphasis bg-dark">'
              + '<i class="bi bi-info-circle me-1"></i>'
              + 'Files were matched faster than their tags could be read, so some '
              + 'artist/album names come from filenames. Refresh to re-read them.'
              + '</div>'
            );
          }
          notice.innerHTML = parts.join('');
        }

        if (!folders.length) {
          section.style.display = 'none';
          list.innerHTML = '';
          emptyFolders = [];
          openTracklists.clear();
          if (badge) badge.textContent = '0 items';
          return;
        }

        section.style.display = 'block';
        if (badge) badge.textContent = data.truncated
          ? `${folders.length} item(s) · partial`
          : `${folders.length} item(s)`;

        emptyFolders = folders.filter((f) => f.status !== 'matched' && !(f.audio_count > 0));
        const withContent = folders.filter((f) => f.status === 'matched' || (f.audio_count || 0) > 0);

        let html = '';
        if (withContent.length) {
          html += '<div class="list-group list-group-flush">'
            + withContent.map(buildFolderRow).join('')
            + '</div>';
        }
        if (emptyFolders.length) {
          html += `
            <div class="list-group list-group-flush">
              <div class="list-group-item d-flex justify-content-between align-items-center">
                <span class="text-muted">
                  <i class="bi bi-folder-x me-1"></i> Empty Folders (${emptyFolders.length})
                </span>
                <button class="btn btn-sm btn-outline-danger py-0" id="pruneEmptyFoldersBtn">
                  <i class="bi bi-trash3"></i> Prune All
                </button>
              </div>
            </div>`;
        }

        list.innerHTML = html;
        attachFolderActions(list);
        bindMatchedTracklistToggles(list);
        restoreOpenTracklists(list);
        honorFolderAnchor();
        // Look up MusicBrainz only for album-sized folders that have no match;
        // the cache/change-signature keeps the 60 s poll from re-requesting.
        enqueueFolderSuggestions(withContent);
      } catch (error) {
        // Same reasoning as the ``success: false`` branch: a transport failure
        // (timeout, 500, gateway HTML) is NOT "no folders". Keep the card
        // visible and say so, so the section can never silently vanish.
        console.error('Error loading unmatched folders:', error);
        try {
          section.style.display = 'block';
          if (badge) badge.textContent = 'error';
          list.innerHTML =
            '<div class="list-group-item text-danger small">'
            + '<i class="bi bi-exclamation-triangle me-1"></i>'
            + 'Could not load folders: '
            + esc(String((error && error.message) || error || 'unknown error'))
            + '</div>';
          honorFolderAnchor();
        } catch (_ignore) { /* never let the error path throw */ }
      } finally {
        unmatchedInFlight = false;
        unmatchedPending = null;
      }
    })();

    return unmatchedPending;
  }

  /** Re-open the tracklists that were open before the last re-render. */
  function restoreOpenTracklists(listEl) {
    if (!listEl || !openTracklists.size) return;

    // Prune ids that no longer exist, so repeated polls cannot grow the set
    // without bound as folders come and go.
    const seen = new Set();

    listEl.querySelectorAll('details.matched-tracklist').forEach((detailsEl) => {
      const releaseId = detailsEl.getAttribute('data-release-id') || '';
      if (!releaseId) return;
      seen.add(releaseId);

      // ``buildFolderRow`` renders `open` when the tracklist is already
      // cached, so this only has to act on the ones it left closed.
      if (!openTracklists.has(releaseId) || detailsEl.open) return;
      detailsEl.open = true;
      loadMatchedTracklist(detailsEl);
    });

    Array.from(openTracklists).forEach((releaseId) => {
      if (!seen.has(releaseId)) openTracklists.delete(releaseId);
    });
  }

  async function deleteFolder(path) {
    return global.api.postJson('/api/downloads/folder/delete', { folder_path: path });
  }

  /**
   * Delete every empty folder.
   * Failures are counted and reported — the previous version used an empty
   * catch, so a folder that failed to delete was silently treated as pruned.
   */
  async function pruneEmptyFolders(button) {
    const folders = emptyFolders.slice();
    if (!folders.length) return;

    const accepted = await global.ui.confirm({
      title: 'Prune empty folders',
      message: `Delete ${folders.length} empty folder${folders.length === 1 ? '' : 's'}?`,
      items: folders.map((f) => f.display_name || f.name),
      tone: 'danger',
      confirmLabel: 'Delete',
    });
    if (!accepted) return;

    return global.buttonState.withBusy(button, 'Pruning…', async () => {
      const failed = [];
      for (const folder of folders) {
        try {
          await deleteFolder(folder.name);
        } catch (error) {
          failed.push(folder.display_name || folder.name);
        }
      }

      if (failed.length) {
        global.toast.error(
          `${failed.length} of ${folders.length} could not be deleted.`,
          'Prune incomplete'
        );
      } else {
        global.toast.success(`Deleted ${folders.length} empty folder(s)`);
      }
      await renderUnmatchedFolders({ force: true });
    });
  }

  /**
   * Scroll to the folders card when the URL asked for it.
   *
   * ⚠️ The navbar's Downloads link is /downloads/monitor#unmatchedFoldersSection.
   * The card starts `display: none` (it is revealed only when folders exist), so
   * the browser's initial hash scroll finds nothing to scroll to and never
   * retries. Clicking Downloads therefore landed on the page top — the very
   * complaint that put the card in its own tab.
   *
   * Runs once per page load, after the card is actually visible.
   */
  let folderAnchorHonored = false;

  function honorFolderAnchor() {
    if (folderAnchorHonored) return;
    if (!global.location || global.location.hash !== '#unmatchedFoldersSection') return;
    const section = document.getElementById('unmatchedFoldersSection');
    if (!section || section.style.display === 'none') return;
    folderAnchorHonored = true;
    section.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }

  function attachFolderActions(listEl) {
    if (!listEl) return;
    // Same selector -> handler table shape as download-queue.js, bound through
    // services/item-groups.js. The confirm and delete handlers keep their
    // button-busy wrapper, which restores the button in a `finally` — the
    // hand-rolled version used to leave it disabled when a request threw.
    global.itemGroups.bindActions(listEl, {
      '.unmatched-match-btn, .unmatched-change-match-btn': function () {
        openFolderMbSearch(
          this.dataset.path,
          this.classList.contains('unmatched-change-match-btn'),
          this.dataset.artist,
          this.dataset.album
        );
      },
      '.unmatched-confirm-btn': function () {
        const btn = this;
        return global.buttonState.withBusy(btn, '', async () => {
          try {
            await global.api.postJson('/api/downloads/confirm-match', {
              folder_path: btn.dataset.path,
              release_mbid: btn.dataset.mbid,
            });
            await renderUnmatchedFolders({ force: true });
            if (typeof global.loadQueueStatus === 'function') global.loadQueueStatus();
          } catch (error) {
            global.toast.error(error.message);
          }
        });
      },
      '.folder-suggestion-apply': function () {
        // Stage the association (writes folder_matches only), then import on
        // confirmation. The suggestion is never applied automatically.
        const btn = this;
        return global.buttonState.withBusy(btn, '', async () => {
          try {
            const path = btn.dataset.folderPath || '';
            const mbid = btn.dataset.releaseMbid || '';
            if (!path || !mbid) {
              global.toast.error('The suggested release is missing an id.');
              return;
            }
            const staged = await global.api.postJson('/api/downloads/folder/associate', {
              folder_path: path,
              mb_id: mbid,
            });
            if (staged && staged.success === false) {
              global.toast.error(staged.error || 'Could not associate the folder.');
              return;
            }

            const accepted = await global.ui.confirm({
              title: 'Import suggested match',
              message: 'Move this folder into the music library using the suggested release?',
              detail: 'The match has been staged. Cancel to keep it staged and press Confirm Match later.',
              tone: 'warning',
              confirmLabel: 'Import',
            });
            if (!accepted) {
              await renderUnmatchedFolders({ force: true });
              global.toast.info('Match staged — press Confirm Match to import.');
              return;
            }

            const result = await global.api.postJson('/api/downloads/confirm-match', {
              folder_path: path,
              release_mbid: mbid,
            });
            if (result && result.success === false) {
              global.toast.error(result.error || 'Import failed.');
              return;
            }
            await renderUnmatchedFolders({ force: true });
            if (typeof global.loadQueueStatus === 'function') global.loadQueueStatus();
            global.toast.success('Folder imported.');
          } catch (error) {
            global.toast.error(error.message);
          }
        });
      },
      '.unmatched-delete-btn': function () {
        const btn = this;
        return (async () => {
          const accepted = await global.ui.confirm({
            title: 'Delete folder',
            message: 'Delete this folder?',
            detail: btn.dataset.path,
            tone: 'danger',
            confirmLabel: 'Delete',
          });
          if (!accepted) return;

          return global.buttonState.withBusy(btn, '', async () => {
            try {
              await deleteFolder(btn.dataset.path);
              await renderUnmatchedFolders({ force: true });
            } catch (error) {
              global.toast.error(error.message);
            }
          });
        })();
      },
    });

    const pruneBtn = listEl.querySelector('#pruneEmptyFoldersBtn');
    if (pruneBtn) {
      pruneBtn.addEventListener('click', () => pruneEmptyFolders(pruneBtn));
    }
  }

  /**
   * Open the shared MusicBrainz search to associate a folder with a release.
   */
  async function openFolderMbSearch(folderPath, isChange, detectedArtist, detectedAlbum) {
    if (typeof global.openGlobalMbSearch !== 'function') {
      global.toast.error('The MusicBrainz search component is not loaded on this page.');
      return;
    }

    // Captured in the closure rather than parked on window._folderMatchTarget,
    // which a second search could overwrite mid-flight.
    const target = folderPath;

    // Albums already in the queue carry a release id, so they can be matched
    // without searching MusicBrainz again — the reported "pick a release
    // that's already there in case it was missed". A failure must not block
    // the normal search.
    let queueAlbums = [];
    try {
      const data = await global.api.getJson('/api/downloads/queue/albums');
      queueAlbums = (data && data.albums) || [];
    } catch (error) {
      console.error('[monitor] queue album list failed:', error);
    }

    global._mbSearchIncludeOwned = true;
    global.openGlobalMbSearch(detectedArtist, detectedAlbum, async function (selected) {
      try {
        const data = await global.api.postJson('/api/downloads/folder/associate', {
          folder_path: target,
          mb_id: selected.id,
        });
        await renderUnmatchedFolders({ force: true });
        // The point of a manual match is seeing WHAT it matched: open the
        // new association's tracklist straight away rather than leaving the
        // row saying only "Matched".
        await showMatchedTracklist(data);
      } catch (error) {
        global.toast.error('Could not associate folder: ' + error.message);
      }
    }, undefined, undefined, { queueAlbums });
  }

  // ── Disk actions ────────────────────────────────────────────────────────

  function discoverFiles(event) {
    const button = event && event.currentTarget;
    return global.buttonState.withBusy(button, 'Scanning…', async () => {
      try {
        await global.api.postJson('/api/downloads/discover', {});
        if (typeof global.loadQueueStatus === 'function') await global.loadQueueStatus();
        await renderUnmatchedFolders({ force: true });
      } catch (error) {
        global.toast.error(error.message);
      }
    });
  }

  function processAlbums(event) {
    const button = event && event.currentTarget;
    return global.buttonState.withBusy(button, 'Processing…', async () => {
      try {
        await global.api.postJson('/api/downloads/process-albums', {});
        if (typeof global.loadQueueStatus === 'function') await global.loadQueueStatus();
        await renderUnmatchedFolders({ force: true });
      } catch (error) {
        global.toast.error(error.message);
      }
    });
  }

  // ── Database cleanup (safe prune) ───────────────────────────────────────
  function _renderDbCleanup(data, ran) {
    const el = document.getElementById('dbCleanupResult');
    if (!el) return;
    if (!data || data.success === false) {
      el.innerHTML = `<span class="text-danger">${esc(data && data.error ? data.error : 'Cleanup failed')}</span>`;
      return;
    }
    if (ran) {
      const r = data.removed || {};
      el.innerHTML = `<span class="text-success">Removed ${r.orphan_album_art || 0} orphaned artwork row(s) and `
        + `${r.queue_tombstones || 0} old queue row(s).</span>`;
    } else {
      el.innerHTML = `<span class="text-muted">Would remove ${data.orphan_album_art || 0} orphaned artwork row(s) and `
        + `${data.queue_tombstones || 0} queue row(s) older than ${data.tombstone_days || 30} days.</span>`;
    }
  }

  function previewDbCleanup(event) {
    const button = event && event.currentTarget;
    return global.buttonState.withBusy(button, 'Checking…', async () => {
      try {
        const data = await global.api.getJson('/api/maintenance/cleanup');
        _renderDbCleanup(data, false);
      } catch (error) {
        global.toast.error(error.message);
      }
    });
  }

  function runDbCleanup(event) {
    const button = event && event.currentTarget;
    return global.buttonState.withBusy(button, 'Cleaning…', async () => {
      try {
        const data = await global.api.postJson('/api/maintenance/cleanup', {
          dry_run: false,
          orphan_album_art: true,
          queue_tombstones: true,
          tombstone_days: 30,
        });
        _renderDbCleanup(data, true);
        if (global.toast.success) global.toast.success('Database cleanup complete');
      } catch (error) {
        global.toast.error(error.message);
      }
    });
  }

  // ── Upcoming releases ───────────────────────────────────────────────────
  //
  // REMOVED 2026-11-26. This page rendered its OWN copy of the upcoming
  // releases table — its own fetch, its own "Library only" filter, its own
  // markup — duplicating /downloads/discover/upcoming. The header now links to
  // that page instead. What is left is the small refresh hook other modules
  // still name; it forwards to the dedicated page's service when present.

  async function refreshUpcomingReleases() {
    // The section is gone, so there is nothing here to render. The dedicated
    // page owns the list and updates itself.
    return;
  }

  async function checkForUpdates() {
    try {
      localStorage.setItem('upcomingReleasesLastChecked', Date.now().toString());
    } catch (e) {
      /* private browsing */
    }
  }

  // ── Page chrome ─────────────────────────────────────────────────────────

  const ACTIONS = {
    // Re-read the downloads folder without waiting for the poll interval.
    'refresh-folders': function () {
      renderUnmatchedFolders({ force: true });
    },
  };

  function bindActions() {
    document.addEventListener('click', function (event) {
      const el = event.target.closest ? event.target.closest('[data-action]') : null;
      if (!el) return;
      const handler = ACTIONS[el.getAttribute('data-action')];
      if (!handler) return;
      event.preventDefault();
      handler(el);
    });
  }

  /**
   * Switch to the tab named by the URL fragment.
   *
   * ⚠️ BOOTSTRAP PILLS IGNORE THE HASH. `/downloads` and `/downloads/search`
   * now redirect here (the three URLs this app used to serve are one page with
   * fewer tabs), keeping their query string and adding `#soulseek` or
   * `#playlists`. Without this, every "Search Soulseek" link in the app would
   * land on the default Folders tab with the requested panel hidden.
   *
   * `#unmatchedFoldersSection` is deliberately not handled: it lives inside the
   * default tab, and honorFolderAnchor() scrolls to it once the card exists.
   */
  function activateTabFromHash() {
    if (!global.location || !global.bootstrap || !global.bootstrap.Tab) return;
    const targetId = String(global.location.hash || '').replace('#', '');
    if (!targetId) return;
    const trigger = document.querySelector('[data-bs-target="#' + targetId + '"]');
    if (!trigger) return;
    global.bootstrap.Tab.getOrCreateInstance(trigger).show();
  }

  // ── Init ────────────────────────────────────────────────────────────────

  document.addEventListener('DOMContentLoaded', function () {
    bindActions();
    activateTabFromHash();
    global.addEventListener('hashchange', activateTabFromHash);

    // Render once for a fast first paint, then keep it current.
    //
    // The one-shot render left the panel frozen at load time: files finishing
    // their download, or a scan started from elsewhere, never appeared. The
    // managed poller pauses in a background tab, never overlaps a request, and
    // stops on teardown — the section is now as live as the queue beside it.
    renderUnmatchedFolders();

    if (document.getElementById('unmatchedFoldersSection')) {
      unmatchedPoller = global.poller.create({
        interval: UNMATCHED_REFRESH_MS,
        onTick: renderUnmatchedFolders,
      });
      unmatchedPoller.start();
    }
  });

  global.renderUnmatchedFolders = renderUnmatchedFolders;
  global.discoverFiles = discoverFiles;
  global.processAlbums = processAlbums;
  global.previewDbCleanup = previewDbCleanup;
  global.runDbCleanup = runDbCleanup;
  global.refreshUpcomingReleasesMonitor = refreshUpcomingReleases;
  global.checkForUpdatesMonitor = checkForUpdates;
})(window);

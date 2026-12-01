/* ==========================================================================
   static/js/pages/artists.js
   Artist list page — Metro jump grid and scan-from-letter.

   Requires: utils/api.js, ui/toast.js, ui/confirm.js

   ── CHANGES FROM THE PREVIOUS VERSION ─────────────────────────────────────
   1. `confirm()` → `ui.confirm()` (async). scanLetterArtists is already
      `async`, so the added `await` is safe.
   2. The confirmation message contained a literal `\n\n` inside a
      single-quoted string built by concatenation — that one was correct, but
      it is now a structured `detail` field so it cannot regress the way the
      `n`-instead-of-`\n` strings elsewhere in the codebase did.
   3. `fetch` + manual `.json()` → `api.postJson`, which surfaces an HTML
      error page as a readable message instead of a JSON parse error.
   4. `alert()` → toast.
   ========================================================================== */

(function (global) {
  'use strict';

  let artistSearchQuery = '';

  function overlay() {
    return document.getElementById('metroJumpOverlay');
  }

  /** Open the jump grid. */
  function openJumpPicker() {
    const el = overlay();
    if (el) el.classList.remove('d-none');
  }

  /**
   * Close the jump grid. Ignores clicks that land inside the panel.
   * @param {Event} [event]
   */
  function closeJumpPicker(event) {
    if (event && event.target !== event.currentTarget && !event.target.closest('.btn-close')) {
      return;
    }
    const el = overlay();
    if (el) el.classList.add('d-none');
  }

  /**
   * Scroll to a letter section.
   * @param {string} letter  a letter, or '#' for the numeric bucket
   */
  function jumpToLetter(letter) {
    closeJumpPicker();
    const sectionId = letter === '#' ? 'section-num' : 'section-' + letter;
    const target = document.getElementById(sectionId);
    if (target) target.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }

  /**
   * Start a scan beginning at the first artist under a letter.
   * @param {string} letter
   * @param {string} scanMode  'forced' for a full rescan, anything else = changes only
   */
  async function scanLetterArtists(letter, scanMode) {
    const fullScan = scanMode === 'forced';
    const scanModeValue = fullScan ? 'forced' : 'changes';

    // Gate on a running scan FIRST: offering to cancel it is the whole point,
    // and asking twice (gate + the letter confirm below) would be noise, so the
    // gate's own dialog replaces the generic one when a scan is active.
    if (global.ScanPreflight) {
      const proceed = await global.ScanPreflight.confirmIfRunning({
        scanName: 'Artist Scan',
      });
      if (!proceed) return;
    }

    const accepted = await global.ui.confirm({
      title: 'Start scan',
      message: `Start a ${fullScan ? 'Full (Forced)' : 'Changes'} scan from letter "${letter}"?`,
      detail: 'This resolves the first matching artist in your local library and scans from there.',
      tone: 'primary',
      confirmLabel: 'Start scan',
    });
    if (!accepted) return;

    try {
      const data = await global.api.postJson('/api/scan/from-artist', {
        letter: letter,
        scan_mode: scanModeValue,
      });

      if (data.success) {
        global.toast.success(
          `Starting from ${data.artist}. Check the dashboard for progress.`,
          `Scan started (${data.mode})`
        );
      } else {
        global.toast.error(data.error || 'Could not start the scan');
      }
    } catch (error) {
      console.error('Error starting scan:', error);
      global.toast.error('Error starting scan: ' + error.message);
    }
  }

  // ── Data-quality indicators ("needs fixing") ────────────────────────────
  //
  // WHY THIS IS HERE: GET /api/artists/corrections already computes exactly
  // this — per-artist duplicate_track_count, disc_inconsistent_count,
  // mbid_inconsistent_count, missing_tracks_count and a needs_correction flag —
  // and its own docstring says "for the artist list page". But nothing ever
  // called it: `git grep artists/corrections` across the whole repo returned
  // only its route decorator. The numbers were computed on every request and
  // thrown away, so there was no way to SEE which artists had bad data without
  // opening each one.
  //
  // This annotates the server-rendered artist rows with what the API reports,
  // adds a reason tooltip, and provides a "needs fixing only" filter. Clicking
  // through still goes to the existing per-artist fixer (artist_corrections),
  // which is where the actual repairs live — this page's job is discovery.
  //
  // KEY MATCHING CAVEAT: the API groups by COALESCE(NULLIF(album_artist,''),
  // artist) — i.e. the ALBUM artist — while these rows come from the artists
  // query. They agree for the normal case, but a collaboration credited
  // differently at album level can miss. The row therefore carries BOTH its
  // display name and its link name as keys and we try each, lowercased.

  const CORRECTIONS_ENDPOINT = '/api/artists/corrections';
  const PROBLEM_LABELS = {
    duplicate_track_count: 'duplicate track',
    // Was 'missing disc number'. That wording described the old (wrong) rule,
    // which counted tracks ABSENT a disc number — but a single-disc album has
    // none by design, so the label told the user to "fix" a clean release.
    // The count is now albums whose disc numbers are INCONSISTENT (some tracks
    // carry one, some do not), so the label says that.
    disc_inconsistent_count: 'disc number inconsistency',
    mbid_inconsistent_count: 'missing MusicBrainz ID',
    missing_tracks_count: 'missing audio file',
    // A genuine MusicBrainz gap INSIDE the album. Trailing/extra cuts come in
    // as `bonus_tracks_count` and get their own GREEN badge — never this one.
    missing_mb_tracks_count: 'missing track',
  };
  const BONUS_LABEL = 'bonus track';

  /** lowercase artist name -> API entry */
  let correctionsByArtist = new Map();
  let correctionsLoaded = false;

  function normaliseKey(value) {
    return String(value || '').trim().toLowerCase();
  }

  function escapeHtml(value) {
    return String(value == null ? '' : value)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function plural(count, label) {
    return `${count} ${label}${count === 1 ? '' : 's'}`;
  }

  function problemEntries(entry) {
    return Object.keys(PROBLEM_LABELS)
      .map((field) => ({
        field,
        label: PROBLEM_LABELS[field],
        count: Number(entry[field]) || 0,
      }))
      .filter((problem) => problem.count > 0);
  }

  /** Human-readable list of what is wrong with one artist. */
  function describeProblems(entry) {
    return problemEntries(entry).map((problem) =>
      plural(problem.count, problem.label)
    );
  }

  function entryForRow(row) {
    // Try both keys the row exposes; the first hit wins.
    const keys = [row.dataset.artistKey, row.dataset.artistLinkKey]
      .map(normaliseKey)
      .filter(Boolean);
    for (const key of keys) {
      const entry = correctionsByArtist.get(key);
      if (entry) return entry;
    }
    return null;
  }

  function annotateRows() {
    document.querySelectorAll('[data-artist-key]').forEach((row) => {
      const entry = entryForRow(row);
      const host = row.querySelector(
        '.artist-correction-labels, .artist-needs-fixing'
      );
      if (!host) return;

      host.innerHTML = '';
      if (!entry) {
        host.style.display = 'none';
        host.removeAttribute('title');
        row.removeAttribute('data-needs-fixing');
        return;
      }

      const problems = problemEntries(entry);
      const bonus = Number(entry.bonus_tracks_count) || 0;
      if (!problems.length && !bonus) {
        // Hide rather than remove: this function is safe to re-run (e.g. after a
        // refresh), and a removed element could never be shown again.
        host.style.display = 'none';
        host.removeAttribute('title');
        row.removeAttribute('data-needs-fixing');
        return;
      }

      host.style.display = '';
      const badges = problems.map(
        (problem) =>
          '<span class="badge bg-danger-subtle text-danger border ' +
          'border-danger-subtle artist-needs-fixing fw-semibold">' +
          escapeHtml(plural(problem.count, problem.label)) +
          '</span>'
      );
      if (bonus) {
        // ⭐ GREEN, and NOT part of `problems`: trailing/bonus tracks are worth
        // downloading, but they are not an incomplete-album correction and must
        // not put the artist in "needs fixing".
        badges.push(
          '<span class="badge bg-success-subtle text-success border ' +
          'border-success-subtle artist-bonus-tracks fw-semibold" ' +
          'title="Bonus tracks to download — not an album gap">' +
          escapeHtml(plural(bonus, BONUS_LABEL)) + ' to download</span>'
        );
      }
      host.innerHTML = badges.join('');

      if (problems.length) {
        host.title = `Needs fixing: ${describeProblems(entry).join(', ')}`;
        row.setAttribute('data-needs-fixing', '1');
      } else {
        host.removeAttribute('title');
        row.removeAttribute('data-needs-fixing');
      }
    });
  }

  function updateCorrectionsSummary() {
    const flagged = document.querySelectorAll('[data-artist-key][data-needs-fixing]').length;
    const summary = document.getElementById('correctionsSummary');
    if (summary) {
      summary.textContent = flagged
        ? `${flagged} artist${flagged === 1 ? '' : 's'} need fixing`
        : 'No artists need fixing';
      summary.className = flagged ? 'badge bg-danger' : 'badge bg-success';
    }
    return flagged;
  }

  /**
   * Show only the rows flagged as needing fixes, and hide letter sections that
   * end up empty so the page does not become a run of blank headings.
   * @param {boolean} onlyProblems
   */
  function applyCorrectionsFilter(onlyProblems) {
    const filtered = onlyProblems === true;
    const query = artistSearchQuery.trim().toLowerCase();

    document.querySelectorAll('[data-artist-key]').forEach((row) => {
      const flagged = row.hasAttribute('data-needs-fixing');
      const name = (row.getAttribute('data-artist-key') || '').toLowerCase();
      const matches = !query || name.includes(query);
      row.style.display = !matches || (filtered && !flagged) ? 'none' : '';
    });

    document.querySelectorAll('.artist-letter-section').forEach((section) => {
      const anyVisible = Array.from(section.querySelectorAll('[data-artist-key]'))
        .some((row) => row.style.display !== 'none');
      section.style.display = anyVisible ? '' : 'none';
    });

    const emptyNote = document.getElementById('correctionsFilterEmpty');
    if (emptyNote) {
      const flagged = document.querySelectorAll('[data-artist-key][data-needs-fixing]').length;
      emptyNote.classList.toggle('d-none', !(filtered && flagged === 0));
    }
  }

  async function loadCorrections() {
    try {
      const data = await global.api.getJson(CORRECTIONS_ENDPOINT);
      correctionsByArtist = new Map(
        Object.entries(data.corrections || {}).map(([key, entry]) => [normaliseKey(key), entry])
      );
      correctionsLoaded = true;
      annotateRows();
      updateCorrectionsSummary();
    } catch (error) {
      // A failure here must not take the artist list down with it — the page is
      // still fully usable without the indicators.
      console.warn('[artists] correction indicators unavailable:', error.message);
      const summary = document.getElementById('correctionsSummary');
      if (summary) summary.textContent = 'Fix indicators unavailable';
    }
  }

  function initCorrections() {
    const toggle = document.getElementById('correctionsOnlyToggle');
    if (toggle) {
      toggle.addEventListener('change', () => applyCorrectionsFilter(toggle.checked));
    }
    const search = document.getElementById('artistSearchInput');
    if (search) {
      search.addEventListener('input', () => {
        artistSearchQuery = search.value || '';
        applyCorrectionsFilter(toggle ? toggle.checked : false);
      });
    }
    // ⚠️ DON'T FETCH AT DOMContentLoaded. The artists page server-renders up to
    // ~1000 rows plus an avatar request per artist; the corrections aggregate
    // (GET /api/artists/corrections) is a heavy count query that used to fire
    // immediately, competing with first paint AND with the page's own images
    // for the connection. Wait until the page is FULLY loaded (all its images
    // are lazy so `load` fires once they've streamed), and after the toggle is
    // wired so the filter never acts on partial data.
    if (document.querySelector('[data-artist-key]')) {
      global.addEventListener('load', () => {
        // requestIdleCallback: run in a quiet slot after the page settles, so
        // the badges pop in instead of blocking the visible render. Falls back
        // to a macrotask where idle callbacks don't exist.
        const run = () => loadCorrections();
        if (typeof global.requestIdleCallback === 'function') {
          global.requestIdleCallback(run, { timeout: 2000 });
        } else {
          setTimeout(run, 0);
        }
      });
    }
  }

  // Escape closes the overlay.
  document.addEventListener('keydown', function (event) {
    if (event.key !== 'Escape') return;
    const el = overlay();
    if (el && !el.classList.contains('d-none')) el.classList.add('d-none');
  });

  document.addEventListener('DOMContentLoaded', initCorrections);

  global.openJumpPicker = openJumpPicker;
  global.closeJumpPicker = closeJumpPicker;
  global.jumpToLetter = jumpToLetter;
  global.scanLetterArtists = scanLetterArtists;
  global.applyCorrectionsFilter = applyCorrectionsFilter;
  global.loadArtistCorrections = loadCorrections;
})(window);

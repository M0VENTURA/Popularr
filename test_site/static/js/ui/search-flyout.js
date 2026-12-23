/* ==========================================================================
   static/js/ui/search-flyout.js
   Unified hybrid search â€” All / In Library / MusicBrainz.
   Typing syncs the input only; searches run on Enter or a filter change.

   Load order:
       utils/dom.js  â†’  utils/api.js  â†’  ui/toast.js
       unified_search.js

   â”€â”€ BUGS FIXED â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
   1. THE MUSICBRAINZ COUNT BADGE RESET ITSELF TO ZERO ON THE LIBRARY TAB.
      On SCOPE_LIBRARY the MB promise was built as:

          fetchMb(...).then(r => { _counts.mb = r.length; updateScopeCounts();
                                   return []; })      // <- resolves EMPTY

      and the shared `.then` that follows did:

          _counts.mb = mbReleases.length;             // <- always 0 here

      without calling updateScopeCounts(). So the real count was written and
      painted, then immediately overwritten with 0. Whether the user saw the
      right number came down to a race: if the library request resolved
      AFTER the MB one, renderLocal() called updateScopeCounts() again and
      repainted the badge as 0. The count is now carried on the resolved
      value instead of via a side effect, so there is one write and one
      paint.

   2. THE ADVANCED-FILTERS PANEL COULD NEVER OPEN.
          setAdvancedFiltersVisible(!panel || panel.classList.get
            ? !panel.classList.contains('d-none') : false);
      `||` binds tighter than `?:`, so the condition was
      `(!panel || panel.classList.get)`. DOMTokenList has no `.get` method,
      so with a panel present that evaluated to `undefined` â€” falsy â€” and the
      ternary ALWAYS produced `false`. Every click called
      setAdvancedFiltersVisible(false).
      (This was already annotated in the file; the corrected form is kept.)

   3. `_mbIndex` GREW WITHOUT BOUND. Every rendered MusicBrainz release was
      cached into it and nothing was ever removed, so a long session held
      every release object from every search. It is now cleared per run.

   4. `hasAdvanced` WAS COMPUTED TWO DIFFERENT WAYS. runSearch() used
      hasAnyAdvancedFilter(adv) â€” driven by ADVANCED_FILTER_KEYS â€” while
      fetchMb() re-derived it from its own hand-written OR chain. Both now
      use the one helper, so adding a filter key cannot leave one of them
      behind. (The previous fix to forward year_to/genre is preserved.)

   NOTE ON esc(): the local implementation is replaced by utils/dom.js's
   escapeHtml, which escapes &, <, >, " and ' â€” the same five entities.
   ========================================================================== */

(function (global) {
  'use strict';

  const SCOPE_ALL = 'all';
  const SCOPE_LIBRARY = 'library';
  const SCOPE_MB = 'mb';
  const MB_LIMIT_ALL_TAB = 12;
  const MB_LIMIT_MB_TAB = 25;
  const MIN_QUERY_LENGTH = 2;
  const SECTION_INLINE_LIMIT = 5;

  let _scope = SCOPE_ALL;
  let _runSeq = 0;
  const _queuedIds = Object.create(null);
  // "A queue/pick request is currently in flight for this release", kept apart
  // from _queuedIds ("already queued"). The picker path is asynchronous and
  // previously recorded NOTHING until its callback fired, so repeat clicks each
  // started a fresh MusicBrainz probe and every result arrived at once.
  const _queuedInFlight = Object.create(null);
  let _mbIndex = Object.create(null);
  const _counts = { all: 0, library: 0, mb: 0 };
  let _lastQuery = null;
  let _lastScope = null;
  let _mbDone = false;
  let _mbResults = [];
  let _mbArtists = [];
  let _selectedArtist = null;
  let _mbState = { degraded: false, warning: '', error: '', retryAfter: 0 };
  let _mbRetryTimer = null;
  // Index into the currently rendered `.us-row` list, or -1 for "nothing
  // highlighted". Kept as an INDEX rather than an element reference because
  // every render replaces the rows wholesale via innerHTML, which would leave
  // a stored element detached from the document.
  let _activeRowIndex = -1;

  function emptyLocalResult() {
    return {
      artists: [], albums: [], compilations: [], live_albums: [],
      eps: [], singles: [], tracks: [],
    };
  }

  let localResult = emptyLocalResult();

  function esc(value) {
    return (global.escapeHtml || ((v) => String(v == null ? '' : v)))(value);
  }

  /**
   * Is *el* actually rendered?
   *
   * The flyout keeps several boxes in sync (#navSearchInput,
   * #dashboardTopSearchInput, its own input) and has to pick one as the query
   * source when none of them holds focus. "In the DOM" is not the same as "on
   * screen": #navSearchInput is `d-none d-lg-block`, so on a phone it exists,
   * is empty, and cannot be focused or typed into. Measured with
   * offsetWidth/Height rather than getComputedStyle so the answer is the same
   * whether the element is hidden by a class, an ancestor, or a stylesheet.
   */
  function isVisible(el) {
    if (!el) return false;
    return !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
  }

  const getModalEl = () => document.getElementById('unifiedSearchModal');
  const getInputEl = () => document.getElementById('unifiedSearchInput');
  const getResultsEl = () => document.getElementById('unifiedSearchResults');
  const getMetaEl = () => document.getElementById('usResultMeta');
  const getErrorEl = () => document.getElementById('unifiedSearchError');

  /**
   * Is the flyout on screen?
   *
   * Every row-navigation entry point must check this. The banner box mirrors
   * the flyout and is ALWAYS present, so without the guard, arrowing in the
   * banner on a closed flyout would move a highlight through rows nobody can
   * see and swallow the keypress via preventDefault.
   */
  const isSearchOpen = () => {
    const modalEl = getModalEl();
    return !!modalEl && !modalEl.classList.contains('d-none');
  };

  // â”€â”€ Recent searches â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
  //
  // Re-running a search is the common case (the same artist, album or track
  // reached for repeatedly), and the flyout starts empty every time.
  //
  // localStorage, not sessionStorage: the point is to survive a restart.
  // Every access is wrapped â€” a browser in private mode can THROW on read, a
  // full quota throws on write, and a corrupt value throws in JSON.parse.
  // Recents are a convenience; none of those may break the flyout.

  const RECENTS_KEY = 'popularr.unifiedSearch.recent';
  const RECENTS_MAX = 8;

  function readRecentSearches() {
    try {
      const store = global.localStorage;
      if (!store) return [];
      const raw = store.getItem(RECENTS_KEY);
      if (!raw) return [];
      const parsed = JSON.parse(raw);
      if (!Array.isArray(parsed)) return [];
      return parsed
        .filter((q) => typeof q === 'string' && q.trim().length >= MIN_QUERY_LENGTH)
        .slice(0, RECENTS_MAX);
    } catch (_e) {
      return [];
    }
  }

  function writeRecentSearches(list) {
    try {
      const store = global.localStorage;
      if (!store) return;
      store.setItem(RECENTS_KEY, JSON.stringify(list.slice(0, RECENTS_MAX)));
    } catch (_e) { /* storage unavailable â€” recents are best-effort */ }
  }

  /**
   * Move `query` to the front of the list, de-duplicated case-insensitively.
   *
   * Case-insensitive de-duplication keeps "Weezer" from displacing "weezer"
   * and then sitting next to it, while the STORED text is the version the user
   * actually typed â€” re-running a recent should reproduce their last search,
   * not a normalised form of it.
   */
  function rememberSearch(query) {
    const q = String(query || '').trim();
    if (q.length < MIN_QUERY_LENGTH) return;
    const key = q.toLowerCase();
    const rest = readRecentSearches().filter((r) => r.toLowerCase() !== key);
    writeRecentSearches([q].concat(rest));
  }

  function forgetSearch(query) {
    const key = String(query || '').trim().toLowerCase();
    writeRecentSearches(readRecentSearches().filter((r) => r.toLowerCase() !== key));
  }

  function recentSearchRows(recents) {
    return recents.map((q) =>
      `<div class="us-row us-recent-row" data-us-recent="${esc(q)}" role="button" tabindex="-1">` +
        '<span class="us-row-icon"><i class="bi bi-clock-history"></i></span>' +
        '<span class="us-row-main">' +
          `<span class="us-row-title d-block">${esc(q)}</span>` +
        '</span>' +
        `<span class="us-row-action btn btn-sm btn-link text-muted p-0" data-us-recent-remove="${esc(q)}" ` +
          'title="Remove from history" aria-label="Remove from history">' +
          '<i class="bi bi-x-lg"></i></span>' +
      '</div>'
    ).join('');
  }

  function recentSearchSection(recents) {
    return '<div class="us-section mb-1 us-recents">' +
      '<div class="us-section-title d-flex align-items-center justify-content-between gap-2">' +
        '<span><i class="bi bi-clock-history me-1"></i>Recent searches</span>' +
        '<button type="button" class="btn btn-sm btn-link us-recents-clear py-0 text-decoration-none text-muted">' +
        'Clear</button>' +
      '</div>' +
      recentSearchRows(recents) +
      '</div>';
  }

  function emptyPromptHtml() {
    return '<div class="text-center text-muted py-5">' +
      '<i class="bi bi-search" style="font-size:2rem;"></i>' +
      `<p class="mt-2 mb-0 small">Type at least ${MIN_QUERY_LENGTH} characters and press Enter</p></div>`;
  }

  /**
   * Run a stored query, as though it had been typed and submitted.
   *
   * Mirrors the text into every box the banner keeps in sync (#navSearchInput
   * and #dashboardTopSearchInput) so the visible query and the one that ran
   * cannot disagree â€” the same mirroring the typing handler performs.
   */
  function applyRecentSearch(query) {
    const q = String(query || '');
    if (!q) return;
    const input = getInputEl();
    if (!input) return;
    input.value = q;
    ['navSearchInput', 'dashboardTopSearchInput'].forEach((id) => {
      const el = document.getElementById(id);
      if (el) el.value = q;
    });
    if (getErrorEl()) getErrorEl().classList.add('d-none');
    setAdvancedFiltersVisible(false);
    runSearch();
  }

  /** Re-render the recents list in place after one is removed or cleared. */
  function refreshRecentView() {
    const resultsEl = getResultsEl();
    const input = getInputEl();
    if (!resultsEl || !input) return;
    if (!isSearchOpen()) return;
    // Only valid while the recents view is the one on screen.
    if (input.value.trim().length >= MIN_QUERY_LENGTH) return;
    if (hasAnyAdvancedFilter(getAdvancedFilters())) return;
    const recents = readRecentSearches();
    resultsEl.innerHTML = recents.length ? recentSearchSection(recents) : emptyPromptHtml();
    resetActiveRow();
  }

  // â”€â”€ Keyboard navigation â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

  /**
   * Every row the user can arrow onto, in DOM order.
   *
   * Queried fresh on each call rather than cached: the results are rebuilt
   * with innerHTML on every render AND on every section expand, so any cached
   * node list would be stale the moment "Show All" is clicked.
   */
  function navigableRows() {
    const resultsEl = getResultsEl();
    if (!resultsEl) return [];
    return Array.prototype.slice.call(resultsEl.querySelectorAll('.us-row'));
  }

  function resetActiveRow() {
    // Delegate rather than just zeroing the index: the CLASS and the
    // aria-current attribute live on the row elements, and those elements
    // survive a close/open cycle (only innerHTML replaces them). Zeroing the
    // index alone therefore left a stale highlight painted on a hidden row
    // that reappeared the next time the flyout was opened â€” which is exactly
    // what this function exists to prevent.
    setActiveRow(-1);
  }

  /**
   * Highlight `index`, or clear the highlight when it is out of range.
   *
   * Accepting an out-of-range index as "nothing active" is what lets ArrowUp
   * at the top of the list step back OUT of the list instead of trapping the
   * user at row 0.
   */
  function setActiveRow(index) {
    const rows = navigableRows();
    rows.forEach((row) => {
      row.classList.remove('us-row-active');
      row.removeAttribute('aria-current');
    });
    if (index < 0 || index >= rows.length) {
      _activeRowIndex = -1;
      return;
    }
    _activeRowIndex = index;
    const row = rows[index];
    row.classList.add('us-row-active');
    // aria-current, NOT aria-selected: these rows are anchors and plain divs,
    // and aria-selected is only valid on listbox/tab/grid roles. aria-current
    // is valid on any element and means exactly "the current item in a set".
    row.setAttribute('aria-current', 'true');
    // `block: 'nearest'` scrolls only when the row is off-screen, so arrowing
    // through already-visible rows does not shift the list under the user.
    if (typeof row.scrollIntoView === 'function') row.scrollIntoView({ block: 'nearest' });
  }

  function moveActiveRow(delta) {
    if (!isSearchOpen()) return false;
    const rows = navigableRows();
    if (!rows.length) return false;
    // Entering the list from the text field: ArrowDown starts at the top,
    // ArrowUp at the bottom, matching every list the user has met before.
    if (_activeRowIndex < 0) {
      setActiveRow(delta > 0 ? 0 : rows.length - 1);
      return true;
    }
    setActiveRow(_activeRowIndex + delta);
    return true;
  }

  function activeRow() {
    // A highlight is only meaningful while its own list is on screen â€” a
    // closed flyout must never turn Enter into "open the last highlighted row".
    if (!isSearchOpen()) return null;
    const rows = navigableRows();
    if (_activeRowIndex < 0 || _activeRowIndex >= rows.length) return null;
    return rows[_activeRowIndex];
  }

  /** Follow the highlighted row, exactly as clicking it would. */
  function activateRow(row) {
    if (!row) return;
    const recent = row.getAttribute('data-us-recent');
    if (recent) {
      applyRecentSearch(recent);
      return;
    }
    // A real click keeps the markup's own semantics: queue rows run their
    // handler through the delegated listener, and MusicBrainz rows honour
    // their target/rel (they open in a new tab).
    if (typeof row.click === 'function') row.click();
  }

  /**
   * Enter: act on the highlighted row, else fall through to a search.
   *
   * Returns true when the key was consumed. Shared by the flyout input and
   * global.submitUnifiedSearch so the two Enter paths cannot disagree about
   * what a highlighted row means.
   */
  function handleEnterKey() {
    const row = activeRow();
    if (!row) return false;
    activateRow(row);
    return true;
  }

  // â”€â”€ Counts & scope â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

  function countLibrary(local) {
    const albumBuckets = (local.albums || []).length + (local.compilations || []).length
      + (local.live_albums || []).length + (local.eps || []).length + (local.singles || []).length;
    return (local.artists || []).length + albumBuckets + (local.tracks || []).length;
  }

  function updateScopeCounts() {
    const labels = { all: _counts.all, library: _counts.library, mb: _counts.mb };
    document.querySelectorAll('#unifiedScopeTabs .nav-link').forEach((tab) => {
      const span = tab.querySelector('.us-scope-count');
      if (!span) return;
      const n = labels[tab.getAttribute('data-scope')] || 0;
      span.textContent = n > 0 ? String(n) : '';
      span.classList.toggle('d-none', n <= 0);
    });
  }

  function markRendered(query) {
    _lastQuery = query;
    _lastScope = _scope;
    // Every render replaces the rows, so any highlight index is now pointing
    // into a list that no longer exists.
    resetActiveRow();
  }

  function selectScope(scope) {
    _scope = (scope === SCOPE_MB || scope === SCOPE_LIBRARY) ? scope : SCOPE_ALL;
    document.querySelectorAll('#unifiedScopeTabs .nav-link').forEach((tab) => {
      const active = tab.getAttribute('data-scope') === _scope;
      tab.classList.toggle('active', active);
      tab.setAttribute('aria-selected', active ? 'true' : 'false');
    });
  }

  // â”€â”€ Filters â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

  function getTypeFilter() {
    const el = document.getElementById('unifiedSearchType');
    return el ? el.value : '';
  }

  /**
   * Every key returned by getAdvancedFilters(). Deriving `hasAdvanced` and
   * the fetchMb payload from ONE list stops them drifting apart: hasAdvanced
   * previously tested only artist/album/track/year and the payload forwarded
   * only those four, so Year-To and Genre were read and silently dropped.
   */
  const ADVANCED_FILTER_KEYS = ['artist', 'album', 'track', 'year', 'year_to', 'genre'];

  function getAdvancedFilters() {
    const val = (id) => {
      const el = document.getElementById(id);
      return el ? el.value.trim() : '';
    };
    return {
      artist: val('unifiedFilterArtist'),
      album: val('unifiedFilterAlbum'),
      track: val('unifiedFilterTrack'),
      year: val('unifiedFilterYear'),
      year_to: val('unifiedFilterYearTo'),
      genre: val('unifiedFilterGenre'),
    };
  }

  function hasAnyAdvancedFilter(adv) {
    return ADVANCED_FILTER_KEYS.some((key) => !!adv[key]);
  }

  // â”€â”€ Fetching â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

  function fetchLibrary(query) {
    return global.api.postJson('/api/search', { query });
  }

  function normalizeMbResult(data) {
    if (Array.isArray(data)) {
      return {
        releases: data, artists: [], degraded: false,
        warning: '', error: '', retryAfter: 0,
      };
    }
    if (!data || typeof data !== 'object') {
      return {
        releases: [], artists: [], degraded: false, warning: '',
        error: 'MusicBrainz returned an invalid response.', retryAfter: 0,
      };
    }
    if (data.error) {
      return {
        releases: [], artists: [], degraded: false, warning: '',
        error: String(data.error),
        retryAfter: Number(data.retry_after_seconds) || 0,
      };
    }
    return {
      releases: Array.isArray(data.releases) ? data.releases : [],
      artists: Array.isArray(data.artists) ? data.artists : [],
      degraded: !!data.degraded,
      warning: String(data.warning || ''),
      error: '',
      retryAfter: Number(data.retry_after_seconds) || 0,
    };
  }

  function failedMbResult(error) {
    const message = (error && error.message)
      ? String(error.message)
      : 'MusicBrainz search failed.';
    return {
      releases: [], artists: [], degraded: false,
      warning: '', error: message, retryAfter: 0,
    };
  }

  /**
   * Search MusicBrainz.
   * @returns {Promise<Object>} normalized result with releases and status flags.
   */
  function fetchMb(query, limit, opts) {
    const options = opts || {};
    // One source of truth â€” see bug 4.
    const hasAdvanced = hasAnyAdvancedFilter(options);

    if (_scope === SCOPE_MB && _selectedArtist && _selectedArtist.id) {
      const selectedPayload = {
        artist_mbid: _selectedArtist.id,
        artist_name: _selectedArtist.name || '',
        include_owned: true,
        limit: 100,
      };
      if (options.type) selectedPayload.type = options.type;
      return global.api.postJson('/api/musicbrainz/search', selectedPayload)
        .then(normalizeMbResult)
        .catch(failedMbResult);
    }

    if (!hasAdvanced && !options.type
        && typeof global.searchMusicBrainzReleases === 'function') {
      return global.searchMusicBrainzReleases(query, '', limit)
        .then(normalizeMbResult)
        .catch(failedMbResult);
    }

    const payload = {};
    if (hasAdvanced) {
      ADVANCED_FILTER_KEYS.forEach((key) => { payload[key] = options[key] || ''; });
      // Artist-only needs the server's artist strategy, not a text search.
      const onlyArtist = options.artist
        && !ADVANCED_FILTER_KEYS.filter((k) => k !== 'artist').some((k) => options[k]);
      if (onlyArtist) payload.artist_only = true;
    } else {
      payload.query = query;
    }
    if (options.type) payload.type = options.type;
    payload.limit = Math.max(limit, 20);
    // The External tab must show MusicBrainz's own matches including albums
    // already in the library; the All tab keeps the server-side dedupe so a
    // local release and its MB twin do not appear twice.
    if (_scope === SCOPE_MB) payload.include_owned = true;

    return global.api.postJson('/api/musicbrainz/search', payload)
      .then((data) => {
        const result = normalizeMbResult(data);
        result.releases = result.releases.slice(0, limit);
        return result;
      })
      .catch(failedMbResult);
  }

  function mbNoticeHtml() {
    if (_scope === SCOPE_LIBRARY || !_mbState) return '';
    let message = '';
    if (_mbState.error) {
      message = `MusicBrainz search failed: ${esc(_mbState.error)}`;
    } else if (_mbState.warning) {
      message = esc(_mbState.warning);
    } else if (_mbState.degraded) {
      message = 'MusicBrainz is temporarily unavailable; results may be incomplete.';
    }
    if (!message) return '';
    return '<div class="alert alert-warning py-2 small mb-2" role="alert">' +
      `<i class="bi bi-exclamation-triangle-fill me-1"></i>${message}</div>`;
  }

  // â”€â”€ Row builders â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

  const IMG_PLACEHOLDER =
    'data:image/svg+xml,%3Csvg xmlns=%22http://www.w3.org/2000/svg%22 width=%2244%22 height=%2244%22%3E%3Crect fill=%22%232a2a2a%22 width=%2244%22 height=%2244%22/%3E%3C/svg%3E';

  /**
   * Build a 44px thumbnail.
   *
   * There is deliberately no inline `onerror` attribute here â€” the fallback
   * is a single delegated capture-phase listener registered in init() (see
   * `resultsEl.addEventListener('error', â€¦, true)`). One listener replaces
   * an attribute on every row, and `error` events do not bubble, which is
   * why that listener must use capture.
   */
  function thumbHtml(src, cls, alt) {
    const source = src || IMG_PLACEHOLDER;
    return `<img src="${esc(source)}" alt="${esc(alt || '')}" loading="lazy" ` +
      `class="${esc(cls)} flex-shrink-0 us-thumb" style="width:44px;height:44px;object-fit:cover;">`;
  }

  function thumbWithBadge(thumb, badgeIcon, badgeClass) {
    return `<span class="us-thumb-wrap">${thumb}` +
      `<span class="us-thumb-badge ${esc(badgeClass)}">${badgeIcon}</span></span>`;
  }

  function fmtDuration(seconds) {
    const s = Number(seconds);
    if (!isFinite(s) || s <= 0) return '';
    const m = Math.round(s / 60);
    if (m >= 60) return `${Math.floor(m / 60)}h ${m % 60}m`;
    return `${m}m`;
  }

  function buildSection(title, items, rower) {
    const count = items.length;
    const visible = items.slice(0, SECTION_INLINE_LIMIT);
    const hidden = items.slice(SECTION_INLINE_LIMIT);
    const toggle = hidden.length
      ? `<button type="button" class="btn btn-sm btn-link us-section-toggle py-0 text-decoration-none" ` +
        `data-count="${count}">Show All ${count} <i class="bi bi-chevron-down"></i></button>`
      : '';

    return '<div class="us-section mb-1">' +
      `<div class="us-section-title d-flex align-items-center gap-2">${title}${toggle}</div>` +
      rower(visible) +
      (hidden.length ? `<div class="us-section-more d-none">${rower(hidden)}</div>` : '') +
      '</div>';
  }

  function toggleSection(btn) {
    const section = btn.closest('.us-section');
    const hiddenEl = section && section.querySelector('.us-section-more');
    if (!hiddenEl) return;
    const expanded = !hiddenEl.classList.contains('d-none');
    hiddenEl.classList.toggle('d-none', expanded);
    btn.innerHTML = expanded
      ? `Show All ${esc(btn.dataset.count || '')} <i class="bi bi-chevron-down"></i>`
      : 'Show Less <i class="bi bi-chevron-up"></i>';
  }

  function filterLocalByType(local, type) {
    if (!type) return local;
    const bucketMap = {
      album: ['albums'],
      single: ['singles'],
      ep: ['eps'],
      compilation: ['compilations'],
      live: ['live_albums'],
      soundtrack: ['albums', 'compilations'],
      remix: ['albums'],
    };
    const keep = bucketMap[type] || [];
    const out = emptyLocalResult();
    keep.forEach((k) => { out[k] = local[k] || []; });
    return out;
  }

  // base.html loads js/utils/artist-names.js before this module. Artists are
  // shown filed ("Offspring, The") so the bucket matches the /artists sections
  // and the ordering the server already applies.
  //
  // The href and the image URL below deliberately keep the RAW name: the
  // inverted form is a display label, not the artist's identity, and using it
  // for either would break the link and the avatar lookup.
  //
  // Falls back to the raw name rather than throwing â€” the flyout must keep
  // working if that script is ever missing.
  const names = global.artistNames || {
    sortName: (v) => (v === null || v === undefined ? '' : String(v)),
  };

  function artistRows(artists) {
    return artists.map((a) => {
      const isVarious = String(a.name || '').trim().toLowerCase() === 'various artists';
      return `<a class="us-row" href="/artist/${global.encodePathSegment(a.name)}">` +
        thumbHtml('/api/artist/image?name=' + encodeURIComponent(a.name),
          'rounded-circle border border-secondary', a.name) +
        '<span class="us-row-main">' +
          `<span class="us-row-title d-block">${esc(names.sortName(a.name))}</span>` +
          `<span class="us-row-sub d-block">${a.track_count} track${a.track_count === 1 ? '' : 's'}` +
          ` - ${a.album_count} album${a.album_count === 1 ? '' : 's'}</span>` +
        '</span>' +
        '<span class="us-row-meta badge bg-secondary-subtle text-secondary-emphasis">Artist</span>' +
        (isVarious
          ? '<span class="us-row-meta badge bg-secondary ms-1" title="Compilation placeholder entity">Compilation</span>'
          : '') +
      '</a>';
    }).join('');
  }

  function mbArtistRows(artists) {
    return artists.map((a) => {
      const exact = !!(a.exact || a.match === 'exact');
      const meta = [a.type, a.country || a.area, a.disambiguation]
        .filter((v) => !!v && String(v).trim()) .slice(0, 2).join(' · ');
      return `<button type="button" class="us-row us-mb-artist-row` +
        `${exact ? ' us-mb-artist-exact' : ''}"` +
        ` data-mb-artist-id="${esc(a.id || '')}"` +
        ` data-mb-artist-name="${esc(a.name || '')}"` +
        ` title="Show albums and compilations for ${esc(a.name || '')}">` +
        '<span class="us-row-icon"><i class="bi bi-person-fill"></i></span>' +
        '<span class="us-row-main">' +
          `<span class="us-row-title d-block">${esc(a.name || '')}</span>` +
          (meta ? `<span class="us-row-sub d-block">${esc(meta)}</span>` : '') +
        '</span>' +
        `<span class="us-row-meta badge ${exact ? 'bg-success' : 'bg-secondary-subtle text-secondary-emphasis'}">` +
          `${exact ? 'Exact artist' : 'Similar artist'}</span>` +
      '</button>';
    }).join('');
  }

  function trackRows(tracks) {
    return tracks.map((t) =>
      `<a class="us-row" href="/track/${encodeURIComponent(t.id)}">` +
        '<span class="us-row-icon"><i class="bi bi-music-note"></i></span>' +
        '<span class="us-row-main">' +
          `<span class="us-row-title d-block">${esc(t.title)}</span>` +
          `<span class="us-row-sub d-block">${esc(t.artist)}${t.album ? ' - ' + esc(t.album) : ''}</span>` +
        '</span>' +
        (t.stars
          ? `<span class="us-row-meta text-warning"><i class="bi bi-star-fill"></i> ${esc(t.stars)}</span>`
          : '') +
      '</a>'
    ).join('');
  }

  function mbReleaseArtist(r) {
    if (r.artist) return r.artist;
    if (r['artist-credit']) {
      return r['artist-credit']
        .map((a) => (typeof a === 'string' ? a : (a.name || a.artist || '')))
        .join(', ');
    }
    return 'Unknown Artist';
  }

  function mbReleaseYear(r) {
    return String(r.first_release_date || r.date || r.year || '').split('-')[0] || '?';
  }

  const SECTION_DEFS = [
    { key: 'albums', label: 'Albums', localLabel: 'Studio Album' },
    { key: 'compilations', label: 'Compilations', localLabel: 'Compilation' },
    { key: 'live_albums', label: 'Live Albums', localLabel: 'Live Album' },
    { key: 'eps', label: 'EPs', localLabel: 'EP' },
    { key: 'singles', label: 'Singles', localLabel: 'Single' },
  ];

  function classifyMbRelease(r) {
    const secondary = (r.secondary_types || []).map((s) => String(s).toLowerCase());
    if (secondary.indexOf('live') !== -1) return 'live_albums';
    if (secondary.indexOf('compilation') !== -1) return 'compilations';
    if (secondary.indexOf('ep') !== -1) return 'eps';
    if (secondary.indexOf('single') !== -1) return 'singles';
    const pt = String(r.category || r.primary_type || '').toLowerCase();
    if (pt === 'ep') return 'eps';
    if (pt === 'single') return 'singles';
    return 'albums';
  }

  function bucketTypeLabel(bucketKey) {
    const def = SECTION_DEFS.find((d) => d.key === bucketKey);
    return def ? def.localLabel : 'Release';
  }

  function releaseRows(items, withQueue) {
    return items.map((it) => {
      const yearSuffix = it.year ? ` (${esc(it.year)})` : '';
      const trackLine = it.track_count
        ? `<span class="us-row-sub d-block">${it.track_count} track${it.track_count === 1 ? '' : 's'}` +
          `${it.duration_total ? ' - ' + fmtDuration(it.duration_total) : ''}</span>`
        : '';
      const listenLine = it.popularity
        ? `<span class="us-row-sub d-block">${Number(it.popularity).toLocaleString()} ListenBrainz listens</span>`
        : '';

      if (it.local || it.owned) {
        const yearPath = it.year ? '/' + it.year : '';
        const href = `/album/${global.encodePathSegment(it.artist)}/${global.encodePathSegment(it.title)}${yearPath}`;
        const localArt = `/api/album/${global.encodePathSegment(it.artist)}/${global.encodePathSegment(it.title)}/art`;
        return `<a class="us-row" href="${href}">` +
          thumbWithBadge(thumbHtml(localArt, 'rounded border border-secondary', it.title),
            '<i class="bi bi-music-note-fill"></i>', 'accent-library-bg') +
          '<span class="us-row-main">' +
            `<span class="us-row-title d-block">${esc(it.title)}${yearSuffix}</span>` +
            `<span class="us-row-sub d-block"><span class="us-artist">By ${esc(it.artist)}</span> Â· ` +
            `<span class="us-type">${esc(it.typeLabel || 'Album')}</span></span>` +
            trackLine +
          '</span>' +
          '<span class="us-row-action btn btn-sm btn-outline-secondary" title="View in library">' +
            '<i class="bi bi-box-arrow-up-right"></i></span>' +
        '</a>';
      }

      const id = it.id || '';
      const queued = !!_queuedIds[id];
      _mbIndex[id] = it.release || null;
      const rel = it.release || {};
      const cover = rel.cover_art_url
        || (id ? `https://coverartarchive.org/release-group/${encodeURIComponent(id)}/front-250` : '');
      const mbUrl = id
        ? `https://musicbrainz.org/release-group/${encodeURIComponent(id)}`
        : '#';
      const featuredBadge = (it.featured || rel.featured)
        ? '<span class="badge bg-info text-dark ms-1" title="Artist appears on a track">Featured</span>'
        : '';

      return `<a class="us-row" href="${mbUrl}" target="_blank" rel="noopener noreferrer">` +
        thumbWithBadge(thumbHtml(cover, 'rounded border border-secondary', it.title),
          '<i class="bi bi-hexagon-fill"></i>', 'accent-mb-bg') +
        '<span class="us-row-main">' +
          `<span class="us-row-title d-block">${esc(it.title)}${yearSuffix}${featuredBadge}</span>` +
          `<span class="us-row-sub d-block"><span class="us-artist">By ${esc(it.artist)}</span> Â· ` +
          `<span class="us-type">${esc(it.typeLabel || 'Release')}</span></span>` +
          trackLine +
          listenLine +
        '</span>' +
        (withQueue
          ? (queued
            ? '<button class="btn btn-sm btn-success" disabled title="Already queued"><i class="bi bi-check2"></i> Queued</button>'
            : `<button class="btn btn-sm btn-outline-primary us-queue-btn" data-mbid="${esc(id)}" ` +
              'title="Queue download via Soulseek"><i class="bi bi-download"></i> Queue</button>')
          : '') +
      '</a>';
    }).join('');
  }

  function ownedKey(artist, title) {
    const norm = (s) => String(s || '').toLowerCase()
      .replace(/\([^)]*\)/g, ' ').replace(/\s+/g, ' ').trim();
    return norm(artist) + '::' + norm(title);
  }

  // Every bucket the LOCAL payload can carry. The server files each album under
  // the bucket its TYPE maps to (``/api/search`` returns ``albums``,
  // ``compilations``, ``live_albums``, ``eps`` and ``singles``), so reading only
  // ``local.albums`` silently dropped every local compilation, live album, EP and
  // single while the result counts â€” which sum all five â€” still counted them.
  // That is the reported "Library 2 but only the track is showing" for a Various
  // Artists album, whose bucket is ``compilations``.
  const LOCAL_RELEASE_BUCKETS = ['albums', 'compilations', 'live_albums', 'eps', 'singles'];

  function buildBuckets(local, mbReleases) {
    const buckets = { albums: [], compilations: [], live_albums: [], eps: [], singles: [] };
    const owned = Object.create(null);

    LOCAL_RELEASE_BUCKETS.forEach((key) => {
      (local[key] || []).forEach((al) => {
        // Prefer the item's own type; fall back to the bucket it was filed in
        // rather than to 'albums', so an unexpected type can never mis-file a
        // compilation as a studio album.
        const bucket = buckets[al.type] ? al.type : (buckets[key] ? key : 'albums');
        buckets[bucket].push({
          title: al.album, artist: al.artist, year: al.year || null,
          typeLabel: al.type_label || 'Album', local: true,
          track_count: al.track_count || null, duration_total: al.duration_total || null,
        });
        owned[ownedKey(al.artist, al.album)] = true;
      });
    });

    (mbReleases || []).forEach((r) => {
      const artist = mbReleaseArtist(r);
      const bucket = classifyMbRelease(r);
      buckets[bucket].push({
        title: r.title, artist, year: mbReleaseYear(r),
        typeLabel: bucketTypeLabel(bucket), local: false, id: r.id || '', release: r,
        track_count: r.track_count || null,
        owned: !!owned[ownedKey(artist, r.title)],
        featured: !!r.featured,
        popularity: Number(r.listen_count) || 0,
      });
    });

    Object.keys(buckets).forEach((k) => {
      buckets[k].sort((a, b) => {
        const ap = Number(a.popularity) || 0;
        const bp = Number(b.popularity) || 0;
        if (ap !== bp) return bp - ap;
        const ay = (a.year === '?' || a.year == null) ? 0 : Number(a.year) || 0;
        const by = (b.year === '?' || b.year == null) ? 0 : Number(b.year) || 0;
        if ((ay > 0) !== (by > 0)) return ay > 0 ? -1 : 1;
        if (ay !== by) return by - ay;
        if (a.local !== b.local) return a.local ? -1 : 1;
        return String(a.title || '').toLowerCase() < String(b.title || '').toLowerCase() ? -1 : 1;
      });
    });

    return buckets;
  }

  function renderCompilationSections(items, withQueue, selectedArtistName) {
    const groups = new Map();
    items.forEach((it) => {
      const artist = String(it.artist || 'Unknown Artist').trim() || 'Unknown Artist';
      const key = artist.toLowerCase();
      if (!groups.has(key)) groups.set(key, { artist: artist, items: [] });
      groups.get(key).items.push(it);
    });

    const isVA = (name) => /^(various artists|various|va|v\/a)$/i.test(String(name || '').trim());
    const selectedKey = String(selectedArtistName || '').trim().toLowerCase();
    const ordered = Array.from(groups.values()).sort((a, b) => {
      const aSelected = !!selectedKey && a.artist.toLowerCase() === selectedKey;
      const bSelected = !!selectedKey && b.artist.toLowerCase() === selectedKey;
      if (aSelected !== bSelected) return aSelected ? -1 : 1;
      const aVA = isVA(a.artist);
      const bVA = isVA(b.artist);
      if (aVA !== bVA) return aVA ? 1 : -1;
      return a.artist.localeCompare(b.artist, undefined, { sensitivity: 'base' });
    });

    return ordered.map((group) => buildSection(
      `Compilations — ${esc(group.artist)} ` +
        `<span class="badge bg-secondary ms-1">${group.items.length}</span>`,
      group.items,
      (list) => releaseRows(list, withQueue)
    )).join('');
  }

  function renderReleaseSections(buckets, withQueue, selectedArtistName) {
    return SECTION_DEFS.map((def) => {
      const items = buckets[def.key] || [];
      if (!items.length) return '';
      if (def.key === 'compilations') {
        return renderCompilationSections(items, withQueue, selectedArtistName);
      }
      return buildSection(
        `${def.label} <span class="badge bg-secondary ms-1">${items.length}</span>`,
        items,
        (list) => releaseRows(list, withQueue)
      );
    }).join('');
  }

  function renderBucketedResults(local, mbReleases, query, opts) {
    const options = opts || {};
    let html = '';

    const artists = local.artists || [];
    if (artists.length) html += buildSection('Artists', artists, artistRows);
    html += renderReleaseSections(buildBuckets(local, mbReleases), options.withQueue);

    if (options.allMbButton && options.mbPending) {
      html += '<div class="text-center my-2 text-muted small">' +
        '<span class="spinner-border spinner-border-sm me-1" role="status"></span> ' +
        'Loading MusicBrainz resultsâ€¦</div>';
    } else if (options.allMbButton && mbReleases.length) {
      html += '<div class="text-center my-2">' +
        '<button type="button" class="btn btn-sm btn-outline-info us-all-mb-btn">' +
        '<i class="bi bi-search"></i> All MusicBrainz results</button></div>';
    }

    const tracks = local.tracks || [];
    if (tracks.length) html += buildSection('Tracks', tracks, trackRows);

    if (!artists.length && !html) {
      html += `<div class="text-center text-muted py-4 small">No library matches for "${esc(query)}"</div>`;
    }
    return html;
  }

  function renderMbTab(local, releases, query, noticeHtml, artists, selectedArtist) {
    const notice = noticeHtml || '';
    if (selectedArtist && selectedArtist.id) {
      const selectedBar =
        '<div class="d-flex align-items-center gap-2 mb-2 flex-wrap">' +
          '<span class="badge bg-success">Artist</span>' +
          `<strong>${esc(selectedArtist.name || '')}</strong>` +
          '<button type="button" class="btn btn-sm btn-link p-0 us-clear-artist">' +
            'Change artist</button>' +
        '</div>';
      if (!releases.length) {
        return notice + selectedBar +
          '<div class="text-center text-muted py-4 small">' +
            `No albums or compilations found for ${esc(selectedArtist.name || query)}.</div>`;
      }
      return notice + selectedBar +
        renderReleaseSections(
          buildBuckets(local || {}, releases), true, selectedArtist.name || ''
        );
    }

    const artistSection = (artists && artists.length)
      ? buildSection('Artists', artists, mbArtistRows)
      : '';

    if (!releases.length) {
      if (notice) return notice + artistSection;
      if (artistSection) return artistSection;
      return '<div class="text-center text-muted py-4"><i class="bi bi-hexagon" style="font-size:2rem;"></i>' +
        `<p class="mt-2 mb-0 small">No MusicBrainz releases found for "${esc(query)}"</p></div>`;
    }
    return notice + artistSection +
      renderReleaseSections(buildBuckets(local || {}, releases), true, '');
  }

  // â”€â”€ Search â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

  function runSearch() {
    const input = getInputEl();
    const resultsEl = getResultsEl();
    if (!input || !resultsEl) return;

    if (_mbRetryTimer) {
      clearTimeout(_mbRetryTimer);
      _mbRetryTimer = null;
    }

    const query = input.value.trim();
    if (_selectedArtist && _selectedArtist.query !== query) {
      _selectedArtist = null;
    }
    if (!_selectedArtist && query !== _lastQuery) {
      _mbArtists = [];
    }
    const adv = getAdvancedFilters();
    const hasAdvanced = hasAnyAdvancedFilter(adv);
    const seq = ++_runSeq;

    if (query.length < MIN_QUERY_LENGTH && !hasAdvanced) {
      // The recents list is what makes this state useful rather than empty â€”
      // re-running a previous search is the common case, and it is also the
      // state the flyout opens in.
      const recents = readRecentSearches();
      resultsEl.innerHTML = recents.length ? recentSearchSection(recents) : emptyPromptHtml();
      if (getMetaEl()) getMetaEl().textContent = '';
      markRendered(query);
      return;
    }
    resultsEl.innerHTML = '<div class="text-center py-5">' +
      '<div class="spinner-border text-primary" role="status">' +
      '<span class="visually-hidden">Loadingâ€¦</span></div></div>';

    // Forward EVERY advanced filter â€” year_to and genre were previously read
    // and then dropped before the request was built.
    const mbOpts = { type: getTypeFilter() };
    ADVANCED_FILTER_KEYS.forEach((key) => { mbOpts[key] = adv[key]; });

    // Only record a search that is actually about to run. Recording any query
    // that reaches this line would fill the list with partial fragments as the
    // user typed.
    rememberSearch(query);

    let localQuery = query;
    if (localQuery.length < MIN_QUERY_LENGTH && hasAdvanced) {
      localQuery = adv.artist || adv.album || adv.track || adv.year || adv.genre || '';
    }

    // Reset per-run state. Both are module-level, so without this an
    // in-flight promise could render the PREVIOUS query's results, and
    // _mbIndex would accumulate every release object ever rendered.
    localResult = emptyLocalResult();
    _mbIndex = Object.create(null);
    _mbDone = false;
    _mbResults = [];
    _mbState = { degraded: false, warning: '', error: '', retryAfter: 0 };

    // Tracks whether the library response has arrived yet, so the two
    // promises below can settle in either order without rendering a
    // misleading intermediate state. See the notes on each `.then`.
    let localSettled = false;

    const localPromise = localQuery.length >= MIN_QUERY_LENGTH
      ? fetchLibrary(localQuery).catch((e) => ({ error: e.message }))
      : Promise.resolve(emptyLocalResult());

    // One MB request in every scope. The count travels on the resolved
    // value; nothing writes _counts.mb as a side effect any more â€” see bug 1.
    const mbLimit = _scope === SCOPE_ALL ? MB_LIMIT_ALL_TAB : MB_LIMIT_MB_TAB;
    const mbPromise = fetchMb(query, mbLimit, mbOpts);

    function renderLocal(local) {
      if (seq !== _runSeq) return;

      const typeFilter = getTypeFilter();
      let filtered = typeFilter ? filterLocalByType(local, typeFilter) : local;
      if (local && local.error) {
        filtered = Object.assign({}, filtered, { error: local.error });
      }

      _counts.library = countLibrary(filtered);
      _counts.all = _counts.library + (_counts.mb || 0);
      updateScopeCounts();
      if (_scope === SCOPE_MB) return;

      const displayQuery = localQuery || query;
      const releaseCount = ['albums', 'compilations', 'live_albums', 'eps', 'singles']
        .reduce((n, k) => n + ((filtered[k] || []).length), 0);

      const counts = [
        `${(filtered.artists || []).length} artist${(filtered.artists || []).length === 1 ? '' : 's'}`,
        `${releaseCount} album${releaseCount === 1 ? '' : 's'}`,
        `${(filtered.tracks || []).length} track${(filtered.tracks || []).length === 1 ? '' : 's'}`,
      ];
      if (_scope === SCOPE_ALL) counts.push(`${_counts.mb || 0} musicbrainz`);
      if (getMetaEl()) getMetaEl().textContent = counts.join(' Â· ');

      const warnHtml = filtered.error
        ? '<div class="alert alert-warning py-2 small mb-2"><i class="bi bi-exclamation-triangle-fill"></i> ' +
          `Library search failed (${esc(filtered.error)}) â€” showing MusicBrainz only.</div>`
        : '';

      // On the Library tab, MB results inform the count badge but are not
      // rendered into the list.
      const mbForRender = _scope === SCOPE_LIBRARY ? [] : (_mbResults || []);

      resultsEl.innerHTML = warnHtml + mbNoticeHtml() + renderBucketedResults(filtered, mbForRender, displayQuery, {
        withQueue: true,
        allMbButton: _scope === SCOPE_ALL,
        mbPending: _scope === SCOPE_ALL && !_mbDone,
      });
      markRendered(query);
    }

    mbPromise.then((mbResult) => {
      if (seq !== _runSeq) return;
      const result = mbResult || {};
      _mbResults = result.releases || [];
      if (!_selectedArtist) {
        _mbArtists = result.artists || [];
      }
      _mbState = {
        degraded: !!result.degraded,
        warning: result.warning || '',
        error: result.error || '',
        retryAfter: Number(result.retryAfter) || 0,
      };
      _mbDone = true;
      _counts.mb = _mbResults.length;
      _counts.all = _counts.library + _counts.mb;
      updateScopeCounts();

      if ((_mbState.degraded || _mbState.warning) && _mbState.retryAfter > 0
          && _scope !== SCOPE_LIBRARY) {
        const delay = Math.max(5, Math.min(_mbState.retryAfter, 60)) * 1000;
        _mbRetryTimer = setTimeout(function () {
          _mbRetryTimer = null;
          if (seq !== _runSeq || !isSearchOpen()) return;
          const currentInput = getInputEl();
          if (!currentInput || currentInput.value.trim() !== query) return;
          runSearch();
        }, delay);
      }

      if (_scope === SCOPE_MB) {
        renderMbScope();
        return;
      }

      // Only render from here once the library response is in. Rendering
      // with a still-empty localResult briefly paints "No library matches
      // for X" â€” or drops the local albums out of the merged list â€” and
      // then repaints a moment later when the library request lands.
      // Whether the user saw that flash was pure request-timing luck.
      if (localSettled) renderLocal(localResult);
    });

    localPromise.then((local) => {
      if (seq !== _runSeq) return;
      localResult = local;
      localSettled = true;

      // The MB tab marks releases already in the library with an "owned"
      // badge, and that marking is derived from localResult. If the MB
      // request resolved FIRST, the tab was rendered before the library
      // data existed and every badge was missing until the next search.
      if (_scope === SCOPE_MB) {
        if (_mbDone) renderMbScope();
        return;
      }
      renderLocal(local);
    });

    /** Render the MusicBrainz tab from whatever data has arrived. */
    function renderMbScope() {
      if (getMetaEl()) {
        getMetaEl().textContent =
          `${_mbResults.length} musicbrainz result${_mbResults.length === 1 ? '' : 's'}`;
      }
      resultsEl.innerHTML = renderMbTab(
        localResult, _mbResults, localQuery || query, mbNoticeHtml(),
        _mbArtists, _selectedArtist
      );
      markRendered(query);
    }
  }

  // â”€â”€ Queueing â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

  function notifyError(message) {
    const errEl = getErrorEl();
    if (!errEl) {
      if (global.toast) global.toast.error(message);
      return;
    }
    errEl.textContent = message;
    errEl.classList.remove('d-none');
    clearTimeout(notifyError._timer);
    notifyError._timer = setTimeout(() => errEl.classList.add('d-none'), 5000);
  }

  function markQueued(btn) {
    btn.classList.replace('btn-outline-primary', 'btn-success');
    btn.innerHTML = '<i class="bi bi-check2"></i> Queued';
    btn.disabled = true;
  }

  /**
   * Queue one release.
   *
   * TWO bugs are fixed here, both reported as "the queue button doesn't show
   * anything when selected, then pressing a few times gives multiple popups
   * ~20 seconds later":
   *
   * 1. NO FEEDBACK. The `openReleasePicker` branch returned immediately
   *    without touching the button, so the click looked ignored while a
   *    MusicBrainz probe (seconds) and then the queue POST ran.
   * 2. NO IN-FLIGHT GUARD. `_queuedIds[id]` was only set inside the picker's
   *    CALLBACK, which fires after the user has picked a version â€” so until
   *    then a second click was not blocked and started ANOTHER probe. N
   *    clicks â†’ N probes â†’ N popups arriving together.
   *
   * A *pick* and a *queue* are different events: picking opens the version
   * flyout, queueing actually enqueues. Only the latter may mark the button
   * "Queued", so the two are tracked separately.
   */
  async function queueRelease(rel, btn) {
    const id = rel.id || '';
    if (!id || _queuedIds[id]) return;

    // Blocks re-clicks for the whole lookup+queue window, not just the POST.
    if (_queuedInFlight[id]) return;
    _queuedInFlight[id] = true;

    const artist = mbReleaseArtist(rel);

    // Show a spinner immediately â€” the release-picker probe is a network
    // round trip measured in seconds, so silence reads as "nothing happened".
    const restoreBusy = (global.buttonState && global.buttonState.setBusy)
      ? global.buttonState.setBusy(btn, 'Queuingâ€¦')
      : function () {};

    // Always clear the guard and the busy state, then either mark the button
    // queued or return it to normal. Shared by both branches so neither can
    // leave the button stuck.
    const settle = (queued) => {
      delete _queuedInFlight[id];
      try { restoreBusy(); } catch (_e) { /* already restored */ }
      if (queued) {
        _queuedIds[id] = true;
        markQueued(btn);
      }
    };

    if (typeof global.openReleasePicker === 'function') {
      let didQueue = false;
      try {
        // `openReleasePicker` is async and resolves once the probe has decided:
        // either it queued the single version, or it opened the version flyout
        // and handed the choice to the user.
        await global.openReleasePicker(id, rel.title || '', artist, () => {
          didQueue = true;
          settle(true);
        });
      } catch (_error) {
        // The picker already surfaced the failure; just release the button.
        if (!didQueue) settle(false);
        return;
      }
      // Flyout open (or probe failed): the request is no longer in flight, so
      // release the guard and restore the button. Leaving it busy while the
      // flyout is open would strand the button forever if the user cancelled.
      if (!didQueue) settle(false);
      return;
    }

    try {
      const data = await global.api.postJson('/api/musicbrainz/download', {
        release_id: id,
        release_title: rel.title || '',
        artist,
        method: 'slskd',
        queue_items_only: true,
      });

      // Nothing enqueued (already owned / already queued) â†’ the API answers
      // 200 with queued:false. Marking the button "Queued" and firing the
      // green pill here would claim a download that will never happen.
      //
      // The track COUNT is authoritative over the `success` flag: the old
      // endpoint answered success:true with queued_tracks:0, so trusting
      // `success` alone reinstates the bug. An explicit queued:false or
      // success:false also fails; a legacy success payload with no counts
      // (queued_tracks undefined) still succeeds.
      const queuedCount = Number(data && data.queued_tracks) || 0;
      const succeeded = !(
        (data && (data.queued === false || data.success === false))
        || (data && data.queued_tracks !== undefined && queuedCount === 0)
      );
      if (!succeeded) {
        settle(false);
        const message = (data && (data.message || data.error))
          || 'Nothing to queue for this release.';
        if (global.toast && typeof global.toast.warning === 'function') {
          global.toast.warning(message);
        } else {
          notifyError(message);
        }
        return;
      }

      settle(true);
      if (global.toast) global.toast.queued(rel.title || 'Release');
    } catch (error) {
      // Delete rather than set false, so the key cannot linger as a
      // permanently-falsy entry in the map.
      delete _queuedIds[id];
      settle(false);
      notifyError('Queue failed: ' + error.message);
    }
  }

  // â”€â”€ Panel / flyout â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

  function setAdvancedFiltersVisible(visible) {
    const panel = document.getElementById('unifiedAdvancedFilters');
    const toggle = document.getElementById('unifiedFiltersToggle');
    const icon = document.getElementById('unifiedFiltersToggleIcon');
    if (!panel) return;
    panel.classList.toggle('d-none', !visible);
    if (icon) icon.className = 'bi bi-chevron-' + (visible ? 'up' : 'right');
    if (toggle) toggle.setAttribute('aria-expanded', visible ? 'true' : 'false');
  }

  function openUnifiedSearch(scope, prefill) {
    const modalEl = getModalEl();
    const input = getInputEl();
    if (!modalEl || !input) return;

    let value = prefill;
    if (value === undefined || value === null) {
      // Banner boxes first — they are the desktop entry point and the ones the
      // rest of this module mirrors. ⚠️ The flyout's OWN box is the last
      // fallback, and it is load-bearing below lg: there the navbar field is
      // `d-none` and always empty, so without this a reopen would assign ''
      // over whatever the user had typed and silently clear the query.
      const navEl = document.getElementById('navSearchInput');
      const dashEl = document.getElementById('dashboardTopSearchInput');
      value = (navEl && navEl.value) || (dashEl && dashEl.value) || input.value || '';
    }

    selectScope(scope || _scope);
    input.value = value;
    setAdvancedFiltersVisible(false);
    if (getErrorEl()) getErrorEl().classList.add('d-none');
    // A reopened flyout must not inherit the previous session's highlight.
    resetActiveRow();

    // The flyout's `top` comes from --navbar-height in popularr.css, which
    // main.js keeps in sync with the real navbar. Setting an inline `top`
    // here would make this a SECOND source of truth that only updated on
    // open â€” so a resize or mobile-menu expand while the flyout was open
    // would leave it detached from the navbar.
    const backdrop = document.getElementById('searchBackdrop');
    modalEl.classList.remove('d-none');
    if (backdrop) backdrop.classList.remove('d-none');

    const navInput = document.getElementById('navSearchInput');
    // Only steal focus into the toolbar box when it is actually on screen. It
    // is `d-none d-lg-block` (the navbar field is desktop-only), and calling
    // focus() on a display:none element is a silent no-op that would leave the
    // caret nowhere — the user taps Search, the flyout opens, and typing goes
    // to the document. When it is hidden the flyout's own input is the right
    // landing spot, since that is the only box the user can see.
    if (isVisible(navInput)) {
      if (navInput !== document.activeElement) navInput.focus();
    } else if (input !== document.activeElement) {
      input.focus();
    }

    if (value === _lastQuery && _scope === _lastScope) return;
    runSearch();
  }

  function closeUnifiedSearch() {
    const modalEl = getModalEl();
    if (!modalEl) return;
    if (_mbRetryTimer) {
      clearTimeout(_mbRetryTimer);
      _mbRetryTimer = null;
    }
    modalEl.classList.add('d-none');
    // Drop the highlight from the list it belonged to.
    resetActiveRow();
    const backdrop = document.getElementById('searchBackdrop');
    if (backdrop) backdrop.classList.add('d-none');
  }

  function syncNavSearchQuery() {
    const navEl = document.getElementById('navSearchInput');
    const dashEl = document.getElementById('dashboardTopSearchInput');
    const input = getInputEl();
    if (!input) return;
    const value = (navEl && navEl.value) || (dashEl && dashEl.value) || '';
    if (input.value !== value) input.value = value;
    if (getErrorEl()) getErrorEl().classList.add('d-none');
    // Cleared from the banner â†’ show the recents too, so both boxes behave
    // the same. A cached re-render only; no request is issued.
    if (!value.trim()) refreshRecentView();
  }

  // â”€â”€ MusicBrainz tracklist table (used by the release picker) â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

  function renderMbReleaseTrackTable(tracks) {
    if (!tracks || !tracks.length) {
      return '<div class="text-muted small px-3 py-2">No tracklist available.</div>';
    }

    const hasDiscs = tracks.some((t) => parseInt(t.disc_number || t.disc || 0, 10) > 1);

    const rows = tracks.map((t) => {
      const num = t.track_number != null ? t.track_number
        : (t.position != null ? t.position : '');
      const disc = parseInt(t.disc_number || t.disc || 0, 10);

      let numLabel = '';
      if (num !== '') numLabel = hasDiscs ? `${disc || 1}-${num}` : String(num);
      else if (disc > 1) numLabel = 'D' + disc;

      const durRaw = parseInt(t.duration_ms || t.duration || t.length || 0, 10);
      let dur = '';
      if (durRaw > 0) {
        // >= 10000 is treated as milliseconds; below that, seconds.
        const secs = durRaw >= 10000 ? Math.round(durRaw / 1000) : Math.round(durRaw);
        dur = `${Math.floor(secs / 60)}:${String(secs % 60).padStart(2, '0')}`;
      }

      return '<tr>' +
        `<td class="text-center text-muted" data-label="#">${esc(String(numLabel))}</td>` +
        `<td data-label="Title">${esc(t.title || '?')}</td>` +
        `<td class="text-muted" data-label="Duration">${esc(dur)}</td>` +
        '</tr>';
    }).join('');

    return '<table class="table table-sm table-hover mb-0 small" data-mobile-cards>' +
      '<thead><tr class="d-none d-md-table-row">' +
      '<th style="width:44px;" class="text-center">#</th><th>Title</th>' +
      '<th style="width:90px;">Duration</th></tr></thead>' +
      `<tbody>${rows}</tbody></table>`;
  }

  // â”€â”€ Filter sheet (mobile) â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

  function updateFilterButtonState() {
    const select = document.getElementById('unifiedSearchType');
    const btn = document.getElementById('unifiedFilterBtn');
    const badge = document.getElementById('unifiedFilterBadge');
    if (!select || !btn) return;

    const active = select.value !== '';
    btn.classList.toggle('active', active);
    if (!badge) return;

    if (active) {
      const opt = select.options[select.selectedIndex];
      badge.textContent = opt ? opt.text : '';
      badge.classList.remove('d-none');
    } else {
      badge.classList.add('d-none');
    }
  }

  function closeUnifiedFilterSheet() {
    const sheet = document.getElementById('usFilterSheet');
    const backdrop = document.getElementById('usFilterBackdrop');
    if (sheet) sheet.remove();
    if (backdrop) backdrop.remove();
  }

  function openUnifiedFilterSheet() {
    const select = document.getElementById('unifiedSearchType');
    if (!select) return;
    closeUnifiedFilterSheet();

    const backdrop = document.createElement('div');
    backdrop.className = 'us-filter-backdrop';
    backdrop.id = 'usFilterBackdrop';
    backdrop.addEventListener('click', closeUnifiedFilterSheet);

    const sheet = document.createElement('div');
    sheet.className = 'us-filter-sheet';
    sheet.id = 'usFilterSheet';

    let html = '<div class="us-filter-sheet-header d-flex justify-content-between align-items-center px-3 py-2">' +
      '<strong><i class="bi bi-funnel me-1"></i>Release Type</strong>' +
      '<button type="button" class="btn-close" aria-label="Close" data-us-sheet-close></button></div>';

    Array.prototype.forEach.call(select.options, (opt) => {
      const value = opt.value || '';
      const active = select.value === value ? ' active' : '';
      html += `<button type="button" class="us-filter-option${active}" data-type="${esc(value)}">` +
        `<span>${esc(opt.text)}</span>` +
        (value === '' ? '' : '<i class="bi bi-check-lg us-filter-check"></i>') +
        '</button>';
    });

    sheet.innerHTML = html;
    document.body.appendChild(backdrop);
    document.body.appendChild(sheet);

    // `.show` drives the slide-in transition defined in popularr.css.
    requestAnimationFrame(() => sheet.classList.add('show'));

    const closeBtn = sheet.querySelector('[data-us-sheet-close]');
    if (closeBtn) closeBtn.addEventListener('click', closeUnifiedFilterSheet);

    sheet.querySelectorAll('.us-filter-option').forEach((btn) => {
      btn.addEventListener('click', function () {
        select.value = this.getAttribute('data-type') || '';
        updateFilterButtonState();
        closeUnifiedFilterSheet();
        runSearch();
      });
    });
  }

  // â”€â”€ Init â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

  document.addEventListener('DOMContentLoaded', function () {
    const modalEl = getModalEl();
    const input = getInputEl();
    const resultsEl = getResultsEl();
    if (!modalEl || !input || !resultsEl) return;

    document.addEventListener('keydown', function (e) {
      if (e.key === 'Escape' && !modalEl.classList.contains('d-none')) {
        closeUnifiedSearch();
        input.blur();
      }
    });

    // ------------------------------------------------------------------
    // Ctrl+K / âŒ˜K opens the unified search.
    //
    // Bound on `document` rather than on the banner input because the whole
    // point is to work when focus is ANYWHERE â€” a shortcut that only fires
    // once you have already clicked into the box saves nobody anything.
    //
    // The modifier check is deliberately `ctrlKey || metaKey` with the other
    // one EXCLUDED, so Ctrl+Cmd+K does not also match. The labels on the
    // matched keys are compared case-insensitively because `key` is 'k' when
    // no modifier is held but 'K' when Shift is part of the combination, and
    // some layouts report the uppercase form regardless.
    //
    // preventDefault stops two real collisions: the browser's own
    // "focus address bar / search" binding, and â€” because Ctrl+K is also
    // bound by several editors and by Chrome's search box â€” jumping the page.
    // ------------------------------------------------------------------
    document.addEventListener('keydown', function (e) {
      if (!(e.ctrlKey || e.metaKey) || e.ctrlKey && e.metaKey) return;
      if (String(e.key || '').toLowerCase() !== 'k') return;
      // Never hijack the combination inside a text field: the user may be
      // typing, and a browser/OS shortcut must keep working there.
      const target = e.target;
      const tag = String((target && target.tagName) || '').toLowerCase();
      if (target && (target.isContentEditable || tag === 'input' || tag === 'textarea' || tag === 'select')) {
        return;
      }
      e.preventDefault();
      openUnifiedSearch();
    });

    // Label the hint with the modifier the platform actually uses: âŒ˜ on Apple
    // hardware, Ctrl everywhere else. Navigator.platform is deprecated but is
    // still the only synchronous way to tell them apart, and a wrong label is
    // merely cosmetic if it is ever unavailable.
    try {
      const isMac = /Mac|iPhone|iPad|iPod/i.test(
        (navigator.userAgentData && navigator.userAgentData.platform) ||
        navigator.platform ||
        navigator.userAgent ||
        ''
      );
      const kbd = document.getElementById('navSearchKbd');
      if (kbd) kbd.textContent = isMac ? 'âŒ˜' : 'Ctrl';
    } catch (_e) { /* cosmetic only */ }

    // Typing syncs text only â€” no live searching.
    input.addEventListener('input', function () {
      const navEl = document.getElementById('navSearchInput');
      if (navEl && navEl.value !== input.value) navEl.value = input.value;
      const dashEl = document.getElementById('dashboardTopSearchInput');
      if (dashEl && dashEl.value !== input.value) dashEl.value = input.value;
      // Clearing the box returns to the recent list. This is a re-render of
      // already-cached text â€” NO request is issued â€” so it does not contradict
      // the "typing syncs text only" rule the line above states. Without it the
      // recents would only ever be reachable by closing and reopening.
      if (!input.value.trim()) refreshRecentView();
    });

    input.addEventListener('keydown', function (e) {
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        // preventDefault stops the caret jumping to the start/end of the text
        // â€” an ArrowUp that also rewrites the caret position reads as the
        // input being reset rather than the list being navigated.
        e.preventDefault();
        moveActiveRow(e.key === 'ArrowDown' ? 1 : -1);
        return;
      }
      if (e.key === 'Enter') {
        e.preventDefault();
        if (handleEnterKey()) return;
        runSearch();
        setAdvancedFiltersVisible(false);
      }
    });

    // The banner box is where the typing usually happens (openUnifiedSearch
    // focuses it back), so the arrows must work there too. It mirrors the
    // flyout input, so what is on screen is the same either way.
    ['navSearchInput', 'dashboardTopSearchInput'].forEach((id) => {
      const el = document.getElementById(id);
      if (!el) return;
      el.addEventListener('keydown', function (e) {
        if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return;
        if (!navigableRows().length) return;
        e.preventDefault();
        moveActiveRow(e.key === 'ArrowDown' ? 1 : -1);
      });
    });

    input.addEventListener('focus', function () { this.select(); });

    // ------------------------------------------------------------------
    // Enter must START a search from the BANNER box, not merely mirror text.
    //
    // The banner input (#navSearchInput) is where the typing actually happens:
    // openUnifiedSearch focuses it back, so the flyout's own input â€” whose Enter
    // handler is right above and works â€” rarely holds focus. The banner's inline
    // handler only called syncNavSearchQuery(), which copies the text across and
    // nothing else, and runSearch is private to this closure, so the markup had
    // no way to reach it. The symptom was exactly that: a query ran only after
    // clicking a Library/All/External tab, because THAT click called runSearch.
    // ------------------------------------------------------------------
    function getQuerySource() {
      // Whichever box the user is typing in owns the query. Only the flyout's
      // own input is ever overwritten, and only when a different box was the
      // active one, so an edit made in the flyout cannot be clobbered.
      const active = document.activeElement;
      const boxes = [
        document.getElementById('navSearchInput'),
        document.getElementById('dashboardTopSearchInput'),
        getInputEl()
      ];
      for (let i = 0; i < boxes.length; i += 1) {
        if (boxes[i] && boxes[i] === active) return boxes[i];
      }
      // Nothing focused (e.g. the magnifier button took focus): the banner box
      // mirrors the flyout, so prefer it — but only a VISIBLE one. The navbar
      // field is the first entry and is hidden below lg, so preferring it
      // blindly would return an empty, off-screen box and submit a blank
      // query on every phone.
      for (let i = 0; i < boxes.length; i += 1) {
        if (isVisible(boxes[i])) return boxes[i];
      }
      return getInputEl();
    }

    global.submitUnifiedSearch = function () {
      const flyoutInput = getInputEl();
      const source = getQuerySource();
      if (flyoutInput && source && source !== flyoutInput && flyoutInput.value !== source.value) {
        flyoutInput.value = source.value;
      }
      // A highlighted row wins over re-running the query: if the user has
      // arrowed onto a result or a recent search, Enter means "open that".
      // Checked here (not only on the flyout input) so the banner box, which is
      // where the typing usually happens, behaves identically.
      if (handleEnterKey()) return;
      // Bypass openUnifiedSearch's "same query as last time" short-circuit:
      // pressing Enter is an explicit instruction to search, so it always runs â€”
      // including when the user re-submits the same text.
      runSearch();
      setAdvancedFiltersVisible(false);
    };

    // Bind Enter on every box the banner wires to the flyout. Done here rather
    // than inline in the markup because runSearch is private to this closure.
    ['navSearchInput', 'dashboardTopSearchInput'].forEach((id) => {
      const el = document.getElementById(id);
      if (!el) return;
      el.addEventListener('keydown', function (e) {
        if (e.key !== 'Enter') return;
        // Also stops any surrounding form from submitting the page.
        e.preventDefault();
        global.submitUnifiedSearch();
      });
    });

    document.querySelectorAll('#unifiedAdvancedFilters input, #unifiedSearchType')
      .forEach((el) => {
        el.addEventListener('focus', function () {
          if (typeof this.select === 'function') this.select();
        });
        el.addEventListener('change', runSearch);
        el.addEventListener('keydown', function (e) {
          if (e.key !== 'Enter') return;
          e.preventDefault();
          runSearch();
          setAdvancedFiltersVisible(false);
        });
      });

    const filtersToggle = document.getElementById('unifiedFiltersToggle');
    if (filtersToggle) {
      filtersToggle.addEventListener('click', function () {
        // The panel is hidden while it HAS d-none, so "should it now be
        // visible?" is simply "does it currently have d-none?".
        const panel = document.getElementById('unifiedAdvancedFilters');
        setAdvancedFiltersVisible(panel ? panel.classList.contains('d-none') : false);
      });
    }

    const filterBtn = document.getElementById('unifiedFilterBtn');
    if (filterBtn) filterBtn.addEventListener('click', openUnifiedFilterSheet);
    updateFilterButtonState();

    document.querySelectorAll('#unifiedScopeTabs .nav-link').forEach((tab) => {
      tab.addEventListener('click', function () {
        selectScope(this.getAttribute('data-scope'));
        if (_scope !== SCOPE_MB) _selectedArtist = null;
        runSearch();
      });
    });

    // Broken-artwork fallback. The old markup carried an inline
    // onerror="this.onerror=null;this.src='â€¦'" on every <img>; this replaces
    // all of them with one listener.
    //
    // CAPTURE IS REQUIRED: `error` events from <img> do not bubble, so a
    // normal (bubbling) listener on the container would never fire. The
    // src check is the equivalent of the old `this.onerror = null` guard â€”
    // without it, a placeholder that itself failed would loop.
    resultsEl.addEventListener('error', function (e) {
      const img = e.target;
      if (!img || img.tagName !== 'IMG') return;
      if (!img.classList.contains('us-thumb')) return;
      if (img.getAttribute('src') === IMG_PLACEHOLDER) return;
      img.setAttribute('src', IMG_PLACEHOLDER);
    }, true);

    // One delegated listener covers the queue buttons, the section
    // expanders, the recent-search rows and the "All MusicBrainz results"
    // button, all of which are re-rendered on every search.
    resultsEl.addEventListener('click', function (e) {
      // Recent searches are plain <div>s, not anchors, so they need their own
      // branch BEFORE any closest() walk that assumes a row is a link.
      const recentRemove = e.target.closest ? e.target.closest('[data-us-recent-remove]') : null;
      if (recentRemove) {
        e.preventDefault();
        e.stopPropagation();
        forgetSearch(recentRemove.getAttribute('data-us-recent-remove'));
        refreshRecentView();
        return;
      }

      const clearAll = e.target.closest ? e.target.closest('.us-recents-clear') : null;
      if (clearAll) {
        e.preventDefault();
        writeRecentSearches([]);
        refreshRecentView();
        return;
      }

      const recentRow = e.target.closest ? e.target.closest('[data-us-recent]') : null;
      if (recentRow) {
        e.preventDefault();
        applyRecentSearch(recentRow.getAttribute('data-us-recent'));
        return;
      }

      if (!e.target.closest) return;

      const queueBtn = e.target.closest('.us-queue-btn');
      if (queueBtn) {
        e.preventDefault();
        const rel = _mbIndex[queueBtn.getAttribute('data-mbid')];
        if (rel) queueRelease(rel, queueBtn);
        return;
      }

      const artistBtn = e.target.closest('.us-mb-artist-row');
      if (artistBtn) {
        e.preventDefault();
        const id = artistBtn.getAttribute('data-mb-artist-id') || '';
        const name = artistBtn.getAttribute('data-mb-artist-name') || '';
        if (!id) return;
        _selectedArtist = { id: id, name: name, query: (getInputEl() ? getInputEl().value.trim() : '') };
        runSearch();
        return;
      }

      const clearArtist = e.target.closest('.us-clear-artist');
      if (clearArtist) {
        e.preventDefault();
        _selectedArtist = null;
        runSearch();
        return;
      }

      const toggle = e.target.closest('.us-section-toggle');
      if (toggle) {
        e.preventDefault();
        toggleSection(toggle);
        return;
      }

      const allMb = e.target.closest('.us-all-mb-btn');
      if (allMb) {
        e.preventDefault();
        openUnifiedSearch(SCOPE_MB);
      }
    });
  });

  global.openUnifiedSearch = openUnifiedSearch;
  global.closeUnifiedSearch = closeUnifiedSearch;
  global.syncNavSearchQuery = syncNavSearchQuery;
  global.closeUnifiedFilterSheet = closeUnifiedFilterSheet;
  global.openUnifiedFilterSheet = openUnifiedFilterSheet;
  global._renderMbReleaseTrackTable = renderMbReleaseTrackTable;

  // Exported for tests/probes only â€” the markup reaches all of this through
  // `openUnifiedSearch` / `submitUnifiedSearch`. Namespaced under ONE key so
  // the page's global namespace does not gain a dozen more bare identifiers.
  global._unifiedSearchInternals = {
    readRecentSearches: readRecentSearches,
    rememberSearch: rememberSearch,
    forgetSearch: forgetSearch,
    writeRecentSearches: writeRecentSearches,
    navigableRows: navigableRows,
    moveActiveRow: moveActiveRow,
    setActiveRow: setActiveRow,
    activeRow: activeRow,
    handleEnterKey: handleEnterKey,
    runSearch: runSearch,
    RECENTS_KEY: RECENTS_KEY,
    RECENTS_MAX: RECENTS_MAX,
  };

  // `toggleUsSection` was a window global solely to serve an inline onclick
  // in buildSection(). That markup now uses the delegated listener above.
})(window);

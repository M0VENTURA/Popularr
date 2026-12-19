/* ==========================================================================
   static/js/services/upcoming-releases.js
   UpcomingReleasesService — shared logic for the upcoming-releases UI
   (dedicated page, download monitor card, dashboard).

   Load order:
       utils/dom.js  →  utils/api.js
       ui/toast.js  →  ui/button-state.js  →  ui/status-badge.js
       upcoming_releases.js

   Single source of truth for:
     - fetching paginated releases from /api/upcoming-releases
     - triggering the Wikipedia scrape + background MusicBrainz refresh
     - live progress polling (renderProgressBadge + /scrape/status)
     - matching releases to MusicBrainz (server-side fallback when no MBID)
     - queueing released albums (POST /api/downloads/queue-upcoming)
     - rendering the month-grouped accordion table

   ── BUGS FIXED ────────────────────────────────────────────────────────────
   1. THE QUEUE BUTTON THREW A SYNTAX ERROR ON EVERY CLICK.
      Its onclick was assembled as:

          'onclick="UpcomingReleasesService.queueFromRow(' + releaseId + ', ' +
          JSON.stringify(release.release_group_mbid || '') + ', ' +
          artistEnc + ', ' + albumEnc + ', this)"'

      `artistEnc` is encodeInlineArg() output — percent-encoded text such as
      `%22Pink%20Floyd%22` — and it was interpolated WITHOUT surrounding
      quotes, producing:

          queueFromRow(42, "abc-123", %22Pink%20Floyd%22, %22Animals%22, this)

      which is not valid JavaScript: "Unexpected token '%'". The sibling
      Search button does it correctly (`'\'' + artistEnc + '\''`); this one
      just never wrapped its two encoded args. Every row's Queue button was
      dead. Now built with addEventListener and a payload held in a closure,
      so there is no string-assembled call to get wrong.

   2. escapeHtml DID NOT ESCAPE QUOTES, AND ITS OUTPUT WENT INTO ATTRIBUTES.
      The local implementation was:

          div.appendChild(document.createTextNode(String(text)));
          return div.innerHTML;

      That serialisation escapes `&`, `<` and `>` but leaves `"` and `'`
      untouched — verified, not assumed. Its result was then interpolated
      into attribute values, e.g.
          title="Scraper rule: ' + escapeHtml(sourceKey) + '"
      so a source_key or artist name containing a double quote closed the
      attribute early and anything after it became markup. utils/dom.js's
      escapeHtml escapes quotes as well, so it is safe in both contexts.

   3. fetchJson LEAKED ITS TIMEOUT. The abort timer was never cleared, so a
      fast response still left a pending setTimeout holding the controller
      until it fired. It also could not distinguish "timed out" from "the
      server returned an error" — every abort surfaced as a bare
      AbortError. utils/api.js handles both.

   ── CHECK BEFORE SHIPPING ─────────────────────────────────────────────────
   injectSourceBadgeStyles() wrote a `.source-key-badge` rule into a <style>
   tag from JavaScript. I flagged `.source-key-badge` earlier as one of five
   near-identical pill recipes in popularr.css — if that rule is already
   there, this injection is a second, competing definition and the JS copy
   should go. The injection is REMOVED here on that basis; if popularr.css
   does NOT define it, add the rule from the supplied CSS addendum instead
   of reinstating the JS.
   ========================================================================== */

(function (global) {
  'use strict';

  const RELEASES_ENDPOINT = '/api/upcoming-releases';
  const QUEUE_ENDPOINT = '/api/downloads/queue-upcoming';
  const DEFAULT_LIMIT = 50;
  const SCRAPE_TIMEOUT_MS = 120000;

  const state = {
    items: [],
    filters: { source: 'all', page: 1, limit: DEFAULT_LIMIT },
    total: 0,
    // Stored releases the display window excludes (see the route's
    // ``outside_window``): the count that makes "discovery found nothing" and
    // "discovery found plenty but you are looking at a 6-week slice" different
    // statements.
    outsideWindow: 0,
    hasMore: false,
  };

  /** A page can hook this to re-render after service mutations. */
  let onRefresh = null;

  function esc(value) {
    return (global.escapeHtml || ((v) => String(v == null ? '' : v)))(value);
  }

  // ── Artwork ─────────────────────────────────────────────────────────────

  /** Cover Art Archive's release-group front cover, by size. */
  function caaReleaseGroupUrl(mbid, size) {
    return 'https://coverartarchive.org/release-group/' +
      encodeURIComponent(String(mbid || '')) + '/front-' + (size || 250);
  }

  /**
   * The artwork URL for an upcoming release, or '' when there is none to ask for.
   *
   * ⭐ PRIORITY, and the first two rungs are different KINDS of request:
   *
   *   1. **Owned** (``album_in_collection``): the app's own art endpoint, which
   *      prefers Navidrome and serves from the database. Same-origin, already
   *      cached, and the picture the rest of the app shows for that album.
   *   2. **Matched** (``release_group_mbid``): the Cover Art Archive, addressed
   *      by RELEASE GROUP. This is what makes art appear at all for an upcoming
   *      release — by definition you do not own it yet, so the local endpoint is
   *      a guaranteed 404 and was the reason every row showed a placeholder.
   *   3. Otherwise ``''`` — the caller renders its placeholder WITHOUT making a
   *      request. That rule is the reason this is a function rather than an
   *      inline expression: a request that can only fail costs a 404 per card
   *      (fifty on a full list) to draw something we could draw for free.
   *
   * ⚠️ A CANDIDATE match is deliberately NOT used. ``mbid_match_status`` of
   * 'candidate' means the scoring pipeline found a plausible release group and
   * is waiting for a human to confirm it. Showing that release's cover would
   * present a GUESS as the artwork of this album — and art is the most
   * believable thing on the card. Same reasoning as ``linkedBadge``: only
   * ``release_group_mbid`` is a confirmed identity.
   *
   * ⚠️ The CAA URL is built HERE and used by the browser directly. That is the
   * established pattern in this codebase — ``ui/search-flyout.js`` and the live
   * ``unified_search.js`` both point at
   * ``coverartarchive.org/release-group/<id>/front-250`` for search results, and
   * the app sets no Content-Security-Policy that would block it. A missing cover
   * answers 404 and the caller's ``onerror`` swaps the placeholder in, so a
   * release with no artwork costs one failed request and no visible damage.
   */
  function releaseArtUrl(release, size) {
    const rel = release || {};
    if (rel.album_in_collection) {
      return '/api/album/' +
        global.encodePathSegment(rel.artist_name || '') + '/' +
        global.encodePathSegment(rel.album_name || '') +
        '/art?s=' + (size || 200);
    }
    if (rel.release_group_mbid) {
      return caaReleaseGroupUrl(rel.release_group_mbid, size || 250);
    }
    return '';
  }

  /**
   * A small inline thumbnail for a table cell, or '' when there is no art.
   *
   * ⚠️ ``onerror`` REPLACES the image with nothing rather than leaving a
   * broken-image glyph: a table cell that shows a torn-icon for a cover the
   * archive does not have is worse than a cell with only the album name. The
   * element is REMOVED (not hidden) so the name keeps its alignment and no
   * empty box remains where the art would have been.
   */
  function artThumb(release, size) {
    const url = releaseArtUrl(release, size || 250);
    if (!url) return '';
    return '<img src="' + esc(url) + '" alt="" loading="lazy" ' +
      'class="ur-thumb flex-shrink-0" ' +
      "onerror=\"this.remove()\">";
  }

  function notifyError(message) {
    if (global.toast) global.toast.error(message);
    else global.alert(message);
  }

  // ── API ─────────────────────────────────────────────────────────────────

  function _normReleaseKey(value) {
    return String(value == null ? '' : value).toLowerCase().replace(/[^a-z0-9]/g, '');
  }

  function _isBlankValue(value) {
    return value == null || (typeof value === 'string' && !value.trim()) ||
      (Array.isArray(value) && !value.length);
  }

  /**
   * Collapse duplicate release rows by MusicBrainz release-group MBID, falling
   * back to the normalised artist/album/type tuple. A duplicate is merged into
   * the row that actually carries the resolved artist so a blank-artist row
   * never renders alongside its populated twin.
   */
  function dedupeReleases(items) {
    const list = Array.isArray(items) ? items : [];
    const grouped = new Map();
    const order = [];

    function keyFor(release) {
      const mbid = String((release && release.release_group_mbid) || '').trim().toLowerCase();
      if (mbid) return 'mbid:' + mbid;
      return 'pair:' + _normReleaseKey(release && release.artist_name) + '|' +
        _normReleaseKey(release && release.album_name) + '|' +
        String((release && release.primary_type) || '').trim().toLowerCase();
    }

    function score(release) {
      return (String((release && release.artist_name) || '').trim() ? 4 : 0) +
        (String((release && release.album_name) || '').trim() ? 2 : 0) +
        ((release && release.release_date) ? 1 : 0) +
        (String((release && release.release_group_mbid) || '').trim() ? 1 : 0);
    }

    list.forEach((release) => {
      if (!release) return;
      const key = keyFor(release);
      if (!grouped.has(key)) {
        grouped.set(key, Object.assign({}, release));
        order.push(key);
        return;
      }
      const current = grouped.get(key);
      let preferred;
      let other;
      if (score(release) > score(current)) {
        preferred = Object.assign({}, release);
        other = current;
        grouped.set(key, preferred);
      } else {
        preferred = current;
        other = release;
      }
      Object.keys(other).forEach((field) => {
        if (_isBlankValue(preferred[field]) && !_isBlankValue(other[field])) {
          preferred[field] = other[field];
        }
      });
    });

    return order.map((key) => grouped.get(key));
  }

  async function fetchReleases(params) {
    const filters = Object.assign({}, state.filters, params || {});
    const qs = new URLSearchParams();

    if (filters.filter && filters.filter !== 'all') qs.set('filter', filters.filter);
    if (filters.source && filters.source !== 'all') qs.set('source', filters.source);
    if (filters.include_queue) qs.set('include_queue', 'true');
    if (filters.window) qs.set('window', filters.window);
    if (filters.split) qs.set('split', filters.split);
    qs.set('page', String(filters.page || 1));
    qs.set('limit', String(filters.limit || DEFAULT_LIMIT));

    const data = await global.api.getJson(`${RELEASES_ENDPOINT}?${qs.toString()}`);
    data.releases = dedupeReleases(data.releases || []);

    state.items = data.releases;
    state.total = data.total || 0;
    state.outsideWindow = Number(data.outside_window) || 0;
    state.hasMore = !!data.has_more;
    state.filters = filters;
    return data;
  }

  /** Distinct release sources + counts, for the Source filter dropdown. */
  async function fetchSources() {
    const data = await global.api.getJson(`${RELEASES_ENDPOINT}/sources`, { timeoutMs: 10000 });
    return data.sources || [];
  }

  function triggerScrape() {
    return global.api.postJson(`${RELEASES_ENDPOINT}/scrape`, {}, { timeoutMs: SCRAPE_TIMEOUT_MS });
  }

  function fetchScrapeStatus() {
    return global.api.getJson(`${RELEASES_ENDPOINT}/scrape/status`, { timeoutMs: 10000 });
  }

  /**
   * Match a release to a MusicBrainz release-group.
   * When `mbid` is null the server falls back to its own MB search.
   *
   * @param {number|string} releaseId
   * @param {string|null} mbid
   * @returns {Promise<Object>}
   */
  async function matchRelease(releaseId, mbid) {
    const body = mbid
      ? { release_group_mbid: mbid, source: 'candidate_confirm' }
      : { source: 'auto_search' };

    const data = await global.api.postJson(
      `${RELEASES_ENDPOINT}/${encodeURIComponent(releaseId)}/match`, body
    );
    if (!data || !data.success) {
      throw new Error((data && data.error) || 'Match failed');
    }
    return data;
  }

  /** Queue a released album (album-typed download_queue item). */
  async function queueDownload(id) {
    const data = await global.api.postJson(QUEUE_ENDPOINT, { upcoming_release_id: id });
    // ``needs_manual_search`` is a POSITIVE outcome the caller acts on, not an
    // error: the server tried to match the release and could not, so the user
    // must pick one. Letting it throw would surface it as a red error toast.
    if (!data.success && !data.needs_manual_search) {
      throw new Error(data.error || 'Queue failed');
    }
    return data;
  }

  // ── Row rendering ───────────────────────────────────────────────────────

  function sourceBadge(release) {
    const sourceKey = String(release.source_key || '').trim();
    if (sourceKey) {
      return `<span class="source-key-badge" title="Scraper rule: ${esc(sourceKey)}">` +
        `<i class="bi bi-wikipedia"></i> ${esc(sourceKey)}</span>`;
    }
    const source = String(release.source || '');
    // ⚠️ DISCOVERY IS ITS OWN SOURCE. The global pass used to stamp its rows
    // with the collection label, so a release from an artist you do NOT own
    // was indistinguishable from one you do. Naming it here is what makes
    // "new releases from other artists" visible at all.
    if (source.toLowerCase().includes('discovery')) {
      return '<span class="badge bg-success-subtle text-success-emphasis"><i class="bi bi-stars"></i> Discovered</span>';
    }
    const isMusicBrainz = source.toLowerCase().includes('musicbrainz');
    return isMusicBrainz
      ? '<span class="badge bg-info-subtle text-info-emphasis"><i class="bi bi-hexagon-fill"></i> MusicBrainz</span>'
      : '<span class="badge bg-secondary-subtle text-secondary-emphasis"><i class="bi bi-wikipedia"></i> Wikipedia</span>';
  }

  /** True when the release date is a real date that is today or earlier. */
  function isReleased(release) {
    const dateText = (release.release_date || '').trim();
    if (!/^\d{4}-\d{2}-\d{2}/.test(dateText)) return false;
    return dateText <= new Date().toISOString().slice(0, 10);
  }

  function typeBadge(release) {
    const rawType = String(release.primary_type || '').trim();
    const type = rawType.toLowerCase();
    if (type === 'album') return '<span class="badge bg-primary-subtle text-primary-emphasis ms-1">Album</span>';
    if (type === 'ep') return '<span class="badge bg-success-subtle text-success-emphasis ms-1">EP</span>';
    if (type === 'single') return '<span class="badge bg-warning-subtle text-warning-emphasis ms-1">Single</span>';
    if (rawType) {
      return `<span class="badge bg-secondary-subtle text-secondary-emphasis ms-1">${esc(rawType)}</span>`;
    }
    return '';
  }

  function linkedBadge(release) {
    if (!release.release_group_mbid) return '';
    const score = release.mbid_match_score
      ? ` (score ${esc(String(release.mbid_match_score))})`
      : '';
    return `<span class="badge bg-info-subtle text-info-emphasis ms-1" ` +
      `title="Linked to MusicBrainz${score}"><i class="bi bi-hexagon-fill"></i></span>`;
  }

  function mbidCell(release, isCandidate) {
    if (release.release_group_mbid) {
      return `<code class="small">${esc(String(release.release_group_mbid).slice(0, 8))}…</code>`;
    }
    if (isCandidate) {
      return `<span class="text-warning small">candidate · ${esc(String(release.mbid_match_score || ''))}</span>`;
    }
    return '<span class="text-muted small">unmatched</span>';
  }

  /**
   * Genre labels for one release: coloured main-genre chips + sub-genre chips.
   *
   * `release.main_genres` is `[{id, display}]` — at most two, strongest first,
   * classified on the SERVER from the release group's MusicBrainz genres. The
   * id becomes a CSS class (`ur-genre--metal`), so the palette lives in
   * `css/upcoming-genres.css` and a new vocabulary root falls back to the
   * neutral chip rather than disappearing.
   *
   * ⚠️ THE TEXT ALWAYS RENDERS, not just the colour. The chips name the genre
   * ("Metal"), so the row is readable without distinguishing red from orange —
   * which matters for colour-blind users and for the phone layout, where the
   * chips are the only label the row carries.
   *
   * `release.sub_genres` rides along as smaller dashed chips and is what makes
   * "Rock" say WHICH rock. Both lists are empty for an unlabelled release, and
   * this returns '' rather than an empty chip.
   */
  function genreBadges(release) {
    const main = Array.isArray(release.main_genres) ? release.main_genres : [];
    const sub = Array.isArray(release.sub_genres) ? release.sub_genres : [];
    if (!main.length && !sub.length) return '';

    const mainChips = main
      .filter((g) => g && (g.id || g.display))
      .map((g) => {
        // The id is vocabulary-controlled and lower-snake on the server, but
        // it arrives over JSON — escape it into the class list by ALLOWING
        // only the shapes a class can hold, rather than trusting it.
        const id = String(g.id || '').toLowerCase().replace(/[^a-z0-9_]/g, '');
        const cls = id ? ` ur-genre--${id}` : '';
        return `<span class="ur-genre${esc(cls)}" title="Main genre: ${esc(g.display || id)}">${esc(g.display || id)}</span>`;
      })
      .join('');

    const subChips = sub
      .filter(Boolean)
      .map((name) => `<span class="ur-subgenre">${esc(name)}</span>`)
      .join('');

    return mainChips + subChips;
  }

  /**
   * Build one table row.
   *
   * Buttons carry only `data-release-index`; the release object stays in
   * `renderedReleases`. Nothing is serialised into an attribute, so the
   * class of failure that killed the Queue button cannot recur.
   */
  function renderReleaseRow(release, index) {
    const released = isReleased(release);
    const dateBadge = released
      ? '<span class="badge bg-primary">Out now</span>'
      : '<span class="badge bg-success">Upcoming</span>';

    const isCandidate = release.mbid_match_status === 'candidate'
      && !!release.candidate_release_group_mbid;

    const actions = [];
    actions.push(
      `<button type="button" class="btn btn-sm btn-outline-info ur-search-btn" ` +
      `data-release-index="${index}" title="Search / Download on MusicBrainz">` +
      '<i class="bi bi-search"></i></button>'
    );

    if (!release.release_group_mbid && isCandidate) {
      actions.push(
        `<button type="button" class="btn btn-sm btn-outline-warning ur-confirm-btn" ` +
        `data-release-index="${index}" ` +
        `title="Confirm MusicBrainz match (score ${esc(String(release.mbid_match_score || ''))})">` +
        '<i class="bi bi-link-45deg"></i> Match</button>'
      );
    } else if (!release.release_group_mbid) {
      actions.push(
        `<button type="button" class="btn btn-sm btn-outline-warning ur-automatch-btn" ` +
        `data-release-index="${index}" title="Auto-match with MusicBrainz">` +
        '<i class="bi bi-magic"></i></button>'
      );
    }

    if (release.in_queue) {
      actions.push('<span class="badge bg-info text-dark align-middle">In Queue</span>');
    } else {
      // ⚠️ A RELEASE DATE IS NOT A PRE-CONDITION FOR QUEUEING.
      //
      // This used to be ``else if (released)``, so an upcoming album had NO
      // Queue button at all until its release date passed — reported as "it
      // also doesn't allow to queue the album if it's not released yet".
      //
      // A future release that is MATCHED on MusicBrainz has a full tracklist, so
      // its individual tracks can be queued now: they will simply sit in the
      // queue until they can be found. The row already explains that in its
      // tooltip, and the server decides what is actually obtainable.
      actions.push(
        `<button type="button" class="btn btn-sm btn-success ur-queue-btn" ` +
        `data-release-index="${index}" title="${released
          ? 'Queue download (release is out)'
          : 'Queue download (searches now for early tracks, falls back to release date if not found)'}">` +
        '<i class="bi bi-download"></i> Queue</button>'
      );
    }

    return '<tr>' +
      `<td data-label="Artist">${esc(release.artist_name || '')}</td>` +
      // ⚠️ The thumbnail goes INSIDE the Album cell rather than in a column of
      // its own. A new <td> would need a matching <th>, a `data-label` for the
      // mobile card layout, and every `colspan` in this table kept in step —
      // four coupled edits to show a 28px picture. Inside the cell it costs
      // nothing and reads as part of the album.
      `<td data-label="Album">${artThumb(release)}${esc(release.album_name || '')}${typeBadge(release)}${linkedBadge(release)}${genreBadges(release)}</td>` +
      `<td data-label="Date"><small>${esc(release.release_date || 'TBA')} ${dateBadge}</small></td>` +
      `<td data-label="Source">${sourceBadge(release)}</td>` +
      `<td data-label="MBID">${mbidCell(release, isCandidate)}</td>` +
      `<td data-label="Action"><div class="d-flex gap-1 flex-wrap">${actions.join('')}</div></td>` +
      '</tr>';
  }

  /** Releases currently on screen, indexed to match data-release-index. */
  let renderedReleases = [];

  function attachRowHandlers(container) {
    const byIndex = (el) => renderedReleases[parseInt(el.dataset.releaseIndex, 10)];

    container.querySelectorAll('.ur-search-btn').forEach((btn) => {
      btn.addEventListener('click', function () {
        const release = byIndex(this);
        if (release) search(release.artist_name || '', release.album_name || '');
      });
    });

    container.querySelectorAll('.ur-automatch-btn').forEach((btn) => {
      btn.addEventListener('click', function () {
        const release = byIndex(this);
        if (release) autoMatch(release.id, this);
      });
    });

    container.querySelectorAll('.ur-confirm-btn').forEach((btn) => {
      btn.addEventListener('click', function () {
        const release = byIndex(this);
        if (release) confirmCandidate(release.id, release.candidate_release_group_mbid, this);
      });
    });

    container.querySelectorAll('.ur-queue-btn').forEach((btn) => {
      btn.addEventListener('click', function () {
        const release = byIndex(this);
        if (release) queueFromRow(release, this);
      });
    });
  }

  function monthLabel(monthKey) {
    // "Unknown Date".substring(0,7) is not parseable — guard rather than
    // rendering "Invalid Date" as a heading.
    const parsed = new Date(monthKey + '-01');
    if (Number.isNaN(parsed.getTime())) return 'Undated';
    return parsed.toLocaleDateString('en-AU', { year: 'numeric', month: 'long' });
  }

  /**
   * Render the month-grouped accordion.
   *
   * @param {string} containerId
   * @param {Array<Object>} items
   * @param {Object} [options]
   */
  function renderTable(containerId, items, options) {
    const container = document.getElementById(containerId);
    if (!container) return;

    const opts = options || {};
    const releases = items || [];

    if (!releases.length) {
      container.innerHTML = opts.emptyHtml ||
        '<div class="text-center py-4"><p class="text-muted mb-0">' +
        esc(opts.emptyMessage || 'No upcoming releases found.') + '</p></div>';
      renderedReleases = [];
      return;
    }

    renderedReleases = releases.slice();

    const grouped = Object.create(null);
    releases.forEach((release, index) => {
      const month = (release.release_date || 'Unknown Date').substring(0, 7);
      if (!grouped[month]) grouped[month] = [];
      grouped[month].push({ release, index });
    });

    const months = Object.keys(grouped).sort();
    const todayMonth = new Date().toISOString().slice(0, 7);
    // ⚠️ UPCOMING FIRST, THEN THE PAST — the server already orders rows that
    // way, and this regrouped them back into month-ascending order, which put
    // October (the start of the 28-day lookback) above the current month. The
    // current month, then every future month soonest-first, then past months
    // most-recent-first.
    const monthDepth = (m) => (m === 'Unknown' || m === 'Unknown Date' ? 3 : 0);
    months.sort((a, b) => {
      const da = monthDepth(a);
      const db = monthDepth(b);
      if (da !== db) return da - db;
      const aFuture = a >= todayMonth;
      const bFuture = b >= todayMonth;
      if (aFuture !== bFuture) return aFuture ? -1 : 1;
      return aFuture ? a.localeCompare(b) : b.localeCompare(a);
    });
    const defaultOpen = months.indexOf(todayMonth) >= 0 ? todayMonth : months[0];

    const sections = months.map((month, idx) => {
      const entries = grouped[month];
      const open = month === defaultOpen;
      const rows = entries.map((e) => renderReleaseRow(e.release, e.index)).join('');

      return `
        <div id="upcomingMonthCard${idx}" class="accordion-item">
          <h2 class="accordion-header">
            <button class="accordion-button${open ? '' : ' collapsed'}" type="button"
                    data-bs-toggle="collapse" data-bs-target="#ucm${idx}">
              <strong>${esc(monthLabel(month))}</strong>
              <span class="badge bg-primary ms-2">${entries.length} release${entries.length === 1 ? '' : 's'}</span>
            </button>
          </h2>
          <div id="ucm${idx}" class="accordion-collapse collapse${open ? ' show' : ''}">
            <div class="accordion-body p-0">
              <div class="table-responsive upcoming-table">
                <table class="table table-hover table-striped table-sm mb-0" data-mobile-cards>
                  <thead>
                    <tr class="d-none d-md-table-row">
                      <th class="col-artist">Artist</th>
                      <th class="col-album">Album</th>
                      <th class="col-date">Date</th>
                      <th class="col-source">Source</th>
                      <th class="col-mbid">MBID</th>
                      <th class="col-action">Action</th>
                    </tr>
                  </thead>
                  <tbody>${rows}</tbody>
                </table>
              </div>
            </div>
          </div>
        </div>`;
    }).join('');

    container.innerHTML = `<div class="accordion" id="upcomingReleaseAccordion">${sections}</div>`;
    attachRowHandlers(container);
  }

  function renderProgressBadge(statusData) {
    const s = statusData || {};
    if (s.status !== 'running') return '';

    const progress = s.total > 0
      ? `${Math.min(Number(s.progress) || 0, Number(s.total))}/${s.total}`
      : String(s.progress || 0);
    const artist = s.current_artist ? ` · ${esc(s.current_artist)}` : '';

    return '<span class="badge bg-info text-dark"><i class="bi bi-arrow-repeat"></i> ' +
      `Refreshing… (${esc(progress)})${artist}</span>`;
  }

  // ── Actions ─────────────────────────────────────────────────────────────

  function search(artist, album) {
    // ⭐ THE SHARED MODAL FIRST, AND IT IS PRE-FILLED.
    //
    // ``searchMusicBrainzRelease`` opens the LEGACY results modal, whose artist
    // and album boxes are only filled from the FILTER inputs — so the release
    // the user clicked was not carried into the search, and the artist/album had
    // to be typed in again by hand. That is the reported "it pops up with a
    // search, but doesn't automatically populate the artist name and album name".
    //
    // ``openGlobalMbSearch(artist, album)`` sets BOTH fields from its arguments
    // and searches immediately once the modal is shown.
    //
    // ⚠️ NO CALLBACK IS PASSED, DELIBERATELY. ``matchIntent`` is
    // ``selectionCallback !== null``, so supplying one turns the modal into a
    // MATCH flow and renders "Match Release" on every result. From the upcoming
    // page the user wants the release ADDED TO THE QUEUE, so the modal must stay
    // a download browser — which is what makes its per-result button read
    // "Add to queue".
    if (typeof global.openGlobalMbSearch === 'function') {
      global.openGlobalMbSearch(artist || '', album || '');
      return;
    }
    // Older trees only. Kept as a fallback rather than a hard failure so a
    // partially built page still opens SOMETHING.
    if (typeof global.searchMusicBrainzRelease === 'function') {
      global.searchMusicBrainzRelease(null, artist, album);
      return;
    }
    console.warn('[upcoming] no MusicBrainz search is available on this page');
    notifyError('MusicBrainz search is unavailable on this page.');
  }

  async function autoMatch(releaseId, button) {
    if (!releaseId) return;
    return global.buttonState.withBusy(button, '', async () => {
      try {
        await matchRelease(releaseId, null);
        if (onRefresh) onRefresh();
      } catch (error) {
        notifyError('Error matching: ' + error.message);
      }
    });
  }

  async function confirmCandidate(releaseId, mbid, button) {
    if (!releaseId || !mbid) return;
    return global.buttonState.withBusy(button, '', async () => {
      try {
        await matchRelease(releaseId, mbid);
        if (onRefresh) onRefresh();
      } catch (error) {
        notifyError('Error confirming match: ' + error.message);
      }
    });
  }

  /**
   * Render the mobile CAROUSEL — one horizontally scrollable row of cards.
   *
   * The dashboard shows a table at lg+ and this below lg (they share one data
   * fetch). It replaced a vertical stack of cards, which was a scroller nested
   * inside the page scroller: a thumb swipe moved the outer page, so the
   * releases felt like a wall you had to scroll past rather than a row you
   * browsed.
   *
   * ⭐ ARTWORK IS CONDITIONAL. `album_in_collection` is set server-side by the
   * upcoming-releases query, and it is the ONLY case where an art request can
   * succeed — /api/album/<artist>/<album>/art resolves against tracks we own,
   * so for an unowned release it is a guaranteed 404. Requesting it anyway
   * would fire one failing request per card (50 of them on a full list) to
   * show the same placeholder we can render without asking. When the album IS
   * in the collection the art is real, so it is fetched and falls back to the
   * placeholder on error.
   */
  function renderCarousel(containerId, items, options) {
    const container = document.getElementById(containerId);
    if (!container) return;

    const opts = options || {};
    const releases = items || [];

    if (!releases.length) {
      container.innerHTML = opts.emptyHtml ||
        '<div class="text-center py-4"><p class="text-muted mb-0">' +
        esc(opts.emptyMessage || 'No upcoming releases found.') + '</p></div>';
      renderedReleases = [];
      return;
    }

    const cards = releases.map((release, index) => {
      const released = isReleased(release);
      const statusClass = released ? 'bg-primary' : 'bg-success';
      const statusText = released ? 'Out now' : 'Upcoming';

      // ⭐ THE ART COMES FROM `releaseArtUrl`, which knows the two places a
      // picture can legitimately come from: the app's own endpoint for an album
      // we own, and the Cover Art Archive for a release we have MATCHED. Only
      // when it returns '' is the placeholder drawn — and then no request is
      // made at all.
      //
      // ⚠️ This used to be `album_in_collection ? <img> : <placeholder>`, so
      // every unowned release — which is what an "upcoming" list mostly is —
      // showed a placeholder disc even when the row was matched to MusicBrainz
      // and its cover was one request away.
      const artUrl = releaseArtUrl(release, 250);
      const art = artUrl
        ? '<img src="' + esc(artUrl) + '" alt="" loading="lazy" ' +
            'onerror="this.replaceWith(Object.assign(document.createElement(\'i\'),' +
            '{className:\'bi bi-disc text-muted fs-2\'}))">'
        : '<i class="bi bi-disc text-muted fs-2" aria-hidden="true"></i>';

      // "Out now" is the pill the brief asks for, and it sits on the artwork
      // so the eye can scan the row by status without reading any text.
      const flag = release.in_queue
        ? '<span class="badge bg-info text-dark ur-card-flag">In Queue</span>'
        : `<span class="badge ${statusClass} ur-card-flag">${statusText}</span>`;

      /*
        ⭐ THE QUEUE ACTION FLOATS ON THE ARTWORK (bottom-right), instead of
        taking a full-width row under the meta line.

        The card's job is to show a cover and a name; a button strip beneath it
        pushed the artwork up and made every card taller for one action. On the
        art it costs no layout at all and lands under the thumb that is already
        on the picture.

        ⚠️ `ur-queue-btn` and `data-release-index` are KEPT on the floating
        button. `attachRowHandlers` binds `.ur-queue-btn` and resolves the
        release through `renderedReleases[data-release-index]`, so a new class
        or a serialised argument would have disconnected the handler — the same
        class of failure that once broke this button with a syntax error (see
        the module header).

        A queued release gets NO floating button: the "In Queue" flag above it
        already states the outcome, and a disabled + beside a flag saying the
        same thing is the redundant second signal the rest of this sheet drops.
      */
      const quickAction = release.in_queue
        ? ''
        : '<button type="button" class="btn btn-sm btn-success ur-card-quick ur-queue-btn" ' +
          `data-release-index="${index}" title="Queue this release for download" ` +
          `aria-label="Queue ${esc(release.album_name || 'release')} for download">` +
          '<i class="bi bi-plus-lg" aria-hidden="true"></i></button>';

      return (
        '<article class="ur-card" role="listitem">' +
          `<div class="ur-card-art">${art}${flag}${quickAction}</div>` +
          `<div class="ur-card-title" title="${esc(release.album_name || '')}">${esc(release.album_name || '')}${typeBadge(release)}</div>` +
          `<div class="ur-card-artist" title="${esc(release.artist_name || '')}">${esc(release.artist_name || '')}</div>` +
          '<div class="ur-card-meta">' +
            `<span class="ur-card-date">${esc(release.release_date || 'TBA')}</span>` +
            linkedBadge(release) +
          '</div>' +
          // The chips go on their OWN line in the card: the card is narrow
          // enough that an inline chip would push the album title into an
          // ellipsis (see upcoming-genres.css).
          (genreBadges(release)
            ? `<div class="ur-card-genres">${genreBadges(release)}</div>`
            : '') +
        '</article>'
      );
    }).join('');

    container.innerHTML = `<div class="ur-carousel" role="list">${cards}</div>`;
    renderedReleases = releases;
    attachRowHandlers(container);
  }

  async function queueById(releaseId, button, title) {
    if (!releaseId) return;
    // "Matching…" while the server runs the MusicBrainz match, then the queue.
    return global.buttonState.withBusy(button, 'Matching…', async () => {
      try {
        const result = await queueDownload(releaseId);

        // ⭐ THE SERVER COULD NOT MATCH A RELEASE — ASK THE USER TO PICK ONE.
        //
        // Reported: *"I added Tyr by pressing queue, but it just added the album
        // name, not each track."* An unmatched release used to become a single
        // dead album row. Now the server tries to match first and, failing that,
        // hands back this signal; the manual search opens pre-filled so the user
        // can choose the release (and each track then queues).
        if (result.needs_manual_search) {
          const artist = result.artist || '';
          const album = result.album || title || '';
          if (typeof global.openGlobalMbSearch === 'function') {
            global.toast.info
              ? global.toast.info(result.error || 'Choose the matching release.')
              : global.toast.warning(result.error || 'Choose the matching release.');
            global.openGlobalMbSearch(artist, album, function () {
              if (onRefresh) onRefresh();
            });
          } else {
            notifyError(result.error || 'No MusicBrainz release matched.');
          }
          return;
        }

        if (result.already_queued) {
          global.toast.warning(`Already in queue${title ? ` — "${title}"` : ''}`);
        } else {
          // The tick is shown BEFORE the refresh below, which re-renders the
          // list and would otherwise replace this button mid-transition — the
          // brief's "immediate feedback after an action".
          if (global.buttonState.setDone) {
            global.buttonState.setDone(button, { label: 'Queued', icon: 'check-lg' });
          }
          // ``queue_shape: 'album'`` = a single album row, not a per-track queue.
          // Say so rather than implying every song is downloading.
          if (result.queue_shape === 'album') {
            global.toast.warning(
              result.message || 'Queued as a single album item — no tracklist was available.'
            );
          } else {
            global.toast.queued(title || 'Release');
          }
        }
        if (onRefresh) onRefresh();
      } catch (error) {
        notifyError('Error queueing: ' + error.message);
      }
    });
  }

  /**
   * Queue from a table row. When the release is linked to a MusicBrainz
   * release-group AND a release picker is available, let the user choose the
   * specific release first; otherwise queue directly.
   */
  function queueFromRow(release, button) {
    const rgMbid = release.release_group_mbid || '';

    if (rgMbid && typeof global.openReleasePicker === 'function') {
      global.openReleasePicker(
        rgMbid,
        release.album_name || '',
        release.artist_name || '',
        function () { if (onRefresh) onRefresh(); }
      );
      return;
    }
    return queueById(release.id, button, release.album_name || '');
  }

  global.UpcomingReleasesService = {
    state,
    set onRefresh(fn) { onRefresh = fn; },
    get onRefresh() { return onRefresh; },
    fetchReleases,
    dedupeReleases,
    fetchSources,
    triggerScrape,
    fetchScrapeStatus,
    matchRelease,
    queueDownload,
    renderTable,
    renderCarousel,
    renderProgressBadge,
    genreBadges,
    search,
    autoMatch,
    confirmCandidate,
    queueById,
    queueFromRow,
    isReleased,
    // Exposed so the artwork rule has ONE implementation a test can call
    // directly, rather than being pinned by pattern-matching the markup it
    // happens to produce. `artThumb` rides along for the same reason: it is
    // the half of the rule that decides whether a request happens at all.
    releaseArtUrl,
    artThumb,
  };

  // NOTE: escapeHtml / encodeInlineArg / decodeInlineArg were exported from
  // this service and are NOT re-exported. escapeHtml now lives in
  // utils/dom.js. The two encode helpers existed only to smuggle values
  // through inline onclick attributes, which no longer happens here — if
  // another file imported them from this service, point it at utils/dom.js's
  // escapeHtml or switch that call site to data attributes too.
})(window);

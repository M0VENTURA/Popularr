/* ==========================================================================
   static/js/pages/dashboard.js
   Dashboard — scan controls, active/recent scans, upcoming releases table.

   Load order:
       utils/dom.js  →  utils/api.js  →  utils/poller.js
       ui/toast.js  →  ui/button-state.js  →  ui/status-badge.js
       services/upcoming-releases.js      (this tree)
       dashboard.js

   ⚠️ The upstream LIVE-tree equivalent of the service is `js/upcoming_releases.js`
   (underscores, at static/js/). Under `features.use_test_site` the rebuilt tree
   is served instead and this page loads `services/upcoming-releases.js`. The two
   are NOT interchangeable — different filenames AND different export shape —
   so a reference to one must never be "corrected" into the other.

   ── THE BIG ONE: postJSON SWALLOWED EVERY FAILURE ─────────────────────────
       async function postJSON(u, b) {
         const r = await fetch(u, {...});
         return r.json().catch(() => ({}));       // <-- everything becomes {}
       }
   No `r.ok` check, and a failed parse resolved to an empty object. A 500, an
   HTML login page, a dropped connection and a real success were
   indistinguishable to every caller. Concretely:

     startPopularityScan    awaited it and ignored the result entirely, so a
                            rejected scan looked identical to a started one
     startNavidromeImport   read `d.success` — always undefined on failure —
                            and printed `d.error || "Failed"`, i.e. always
                            the generic "Failed" with the real reason lost
     startNavidromeServerScan  same
     addUpcomingReleaseToQueueDashboard  same, on a queue write

   Replaced with api.postJson, which throws, so every call site carries a
   try/catch that surfaces the actual error.

   ⚠️ THE THREE SCAN STARTERS NAMED ABOVE NO LONGER EXIST. They moved into the
   shared scan sheet and were deleted from this file — see "Scan controls"
   below for why, and for the one function of that family that survived.
   `addUpcomingReleaseToQueueDashboard` is gone too. The note is kept because
   it is the reason api.postJson exists at all, and because "it reported
   success on failure" is the bug class to watch for in anything added here.

   ── OTHER FIXES ───────────────────────────────────────────────────────────
   1. `window.onerror` was overridden to console.error. It returned undefined
      (so the default handler still ran) but it clobbered any other global
      error handler and reported nothing to the server. Removed — it was
      described in its own comment as "for development debugging".

   2. THREE bare setIntervals, none cleared: updateAll @5s, the upcoming
      table @30min, and a player-bar visibility check @2s. All still ran in
      a backgrounded tab. Now managed pollers.

   3. The player-bar poll was a 2-second DOM poll for a class change. It is
      now driven by the same `player-visible` body class player.js already
      sets, so the timer is gone entirely.

   4. `escapeHtml` used createTextNode + innerHTML, which does NOT escape
      quotes — and its output went into `title="…"` attributes in the
      upcoming table. utils/dom.js's version escapes all five entities.

   5. `fE()` (elapsed formatter) renamed to formatElapsed and kept local: it
      produces the " — 3m 20s" SUFFIX including the em dash, so it is not
      interchangeable with formatDuration from utils/dom.js.

   NOTE: `.source-key-badge` IS defined in popularr.css (two rules: the badge and
   its mobile variant). This comment used to claim it had "NO definition" and
   that the rule had to be re-added — both were stale: the CSS rule was added,
   and the local `_buildUpcomingReleaseRow` that this note was written about no
   longer exists here (the upcoming table is rendered entirely by
   services/upcoming-releases.js). Kept as a correction so the note is not
   re-added on the strength of the old claim.
   ========================================================================== */

(function (global) {
  'use strict';

  const STATUS_POLL_MS = 5000;
  //: Poll pace while NOTHING is running. The dashboard was polling four
  //: endpoints every 5 seconds forever — ~2,900 requests an hour on a page
  //: someone leaves open, to discover that nothing has changed. Idle is the
  //: overwhelmingly common state, so it gets the slow pace and the fast one is
  //: kept for when something is actually moving.
  const STATUS_POLL_IDLE_MS = 60000;
  const UPCOMING_REFRESH_MS = 30 * 60 * 1000;

  let statusPoller = null;
  let upcomingPoller = null;
  let tableFilter = 'all';
  let lastRecentScansPayload = null;

  function esc(value) {
    return (global.escapeHtml || ((v) => String(v == null ? '' : v)))(value);
  }

  /**
   * Escape for a DOUBLE-QUOTED HTML ATTRIBUTE.
   *
   * `esc` delegates to utils/dom.js's escapeHtml, which DOES escape quotes —
   * but this helper is kept explicit and local rather than relying on that
   * detail from a distance, because the alert id it carries is built from
   * ARTIST NAMES. In the live tree's copy `escapeHtml` does NOT escape quotes,
   * and the two files are meant to read as the same implementation.
   *
   * ⚠️ Built from split/join rather than a character-class regex ON PURPOSE. The
   * escaping set contains BOTH quote characters, so a regex literal would carry
   * them itself — and `tests/js/_extract.js` deliberately does not understand
   * regex literals, so it would read those quotes as string delimiters and fail
   * to brace-match this function out of the shipped source. A probe cannot drive
   * what it cannot extract.
   */
  function escapeAttr(value) {
    return String(value == null ? '' : value)
      .split('&').join('&amp;')
      .split('<').join('&lt;')
      .split('>').join('&gt;')
      .split('"').join('&quot;')
      .split("'").join('&#39;');
  }

  // ── Dismissible dashboard alerts ────────────────────────────────────────
  //
  // The "artists skipped / abandoned" banner is rebuilt from /api/scan-progress
  // on EVERY poll, so removing the element alone brought it straight back —
  // which is why it read as a message with no way to dismiss it. The dismissal
  // has to be remembered somewhere that survives the re-render AND a reload.
  //
  // ⚠️ KEYED ON A FINGERPRINT OF THE CONTENT, not on the scan type and not as
  // a plain boolean. Dismissing means "I have seen THIS", not "never tell me
  // about this again" — a coarser key would swallow the NEXT abandonment, which
  // is the one that actually needs attention.
  //
  // localStorage rather than sessionStorage: an artist abandoned an hour ago is
  // just as true in a new tab, and the report was "it's still there when I come
  // back".
  const DISMISSED_ALERTS_KEY = 'popularr.dismissedDashboardAlerts';

  function readDismissedAlerts() {
    try {
      const raw = (global.localStorage || {}).getItem(DISMISSED_ALERTS_KEY);
      const parsed = raw ? JSON.parse(raw) : null;
      return parsed && typeof parsed === 'object' ? parsed : {};
    } catch (_error) {
      // Private browsing / corrupt value: treat as "nothing dismissed". The
      // banner then reappears, which is the safe direction — never the reverse.
      return {};
    }
  }

  function writeDismissedAlerts(map) {
    try {
      (global.localStorage || {}).setItem(DISMISSED_ALERTS_KEY, JSON.stringify(map));
    } catch (_error) {
      /* quota / private browsing — the banner simply returns next poll */
    }
  }

  /**
   * A stable id for ONE scan's abandonment set.
   *
   * Sorted at both levels so the id does not depend on object key order, and
   * built from artist NAMES and REASONS: a re-run that abandons a different
   * artist — or the same artist for a different reason — is a different id, and
   * therefore shows up instead of staying hidden behind an old dismissal.
   */
  function abandonedFingerprint(scan) {
    const entries = Object.entries((scan && scan.abandoned_artists) || {});
    const parts = entries.map(([artistName, records]) => {
      const recs = Array.isArray(records) ? records : [];
      const reasons = recs
        .map((r) => `${(r && r.reason) || 'unknown'}|${r && r.abandoned ? 'abandoned' : 'failed'}`)
        .sort();
      return `${artistName}=>${reasons.join(',')}`;
    });
    return `${(scan && scan.scan_type) || 'scan'}::${parts.sort().join(';')}`;
  }

  function isAlertDismissed(id) {
    return Object.prototype.hasOwnProperty.call(readDismissedAlerts(), id);
  }

  /**
   * Acknowledge an alert, and take it off the screen NOW.
   *
   * The elements are removed directly rather than waiting for the next poll:
   * five seconds of a dismissed banner still sitting there reads as a button
   * that did not work. Elements are matched by PROPERTY, not by an attribute
   * selector — the id contains quotes, `|` and `>`, none of which are safe to
   * splice into `querySelectorAll`.
   */
  function dismissDashboardAlert(id) {
    if (!id) return;
    const map = readDismissedAlerts();
    map[id] = Date.now();
    writeDismissedAlerts(map);
    document.querySelectorAll('[data-alert-id]').forEach((el) => {
      if (el.getAttribute('data-alert-id') === id) el.remove();
    });
  }

  /*
   * ONE delegated listener for both alert actions, instead of inline onclick.
   *
   * Data attributes rather than `onclick="fn('…')"`: the argument is a
   * fingerprint built from artist names, and threading that through a JS string
   * inside an HTML attribute is exactly the quoting problem this avoids. It
   * also keeps both buttons out of the reach of
   * `test_rebuilt_pages_have_no_dead_buttons`, which parses inline handlers.
   */
  document.addEventListener('click', (event) => {
    const target = event.target;
    if (!target || typeof target.closest !== 'function') return;

    if (target.closest('.js-dismiss-alert')) {
      const alertEl = target.closest('[data-alert-id]');
      if (alertEl) dismissDashboardAlert(alertEl.getAttribute('data-alert-id'));
      return;
    }

    if (target.closest('.js-restart-queue-processor')) {
      restartQueueProcessorFromDashboard();
    }
  });

  /**
   * Elapsed-time SUFFIX, e.g. " — 3m 20s".
   * Not interchangeable with formatDuration: it includes the separator and
   * returns '' for falsy input rather than 'N/A'.
   */
  function formatElapsed(seconds) {
    if (!seconds) return '';
    return ` — ${Math.floor(seconds / 60)}m ${Math.floor(seconds % 60)}s`;
  }

  // ── Scan controls ───────────────────────────────────────────────────────
  //
  // The scan STARTERS are not in this file. Every start goes through the shared
  // scan sheet (`components/_scan_modal.html` + `js/ui/scan-modal.js`), which
  // owns the mode list, the Force / Restart options, the preflight gate and the
  // dispatch, and calls the same endpoints this file used to.
  //
  // A parallel copy of that whole flow used to live here — startPopularityScan,
  // runDashboardPopularityScan, pollPopularityStatus, startNavidromeImport,
  // startNavidromeServerScan, stopNavidromeSync, pollNavidromeStatus,
  // startEssentiaScan, stopEssentiaScan, pollEssentiaStatus and
  // checkNavidromeConnectivity — driving the tabbed engine panel that
  // `Pages/dashboard.html` no longer renders. Every `getElementById` in them
  // resolved to null, so not one of them could run.
  //
  // They were DELETED rather than left in place precisely BECAUSE they did not
  // throw. A reader would see `#popScanSelector` being read and conclude the
  // dashboard still owned that control — a comment-shaped lie with a body. The
  // survivors are below: `stopAllScans` (the scanner card's Stop button) and
  // everything from `scanDisplayName` down.
  //
  // Both of the helpers those functions shared are gone with them: `setStatus`
  // (whose only callers were the six pollers) and `scanGate` (whose only
  // callers were the starters — the sheet runs its own preflight).

  async function stopAllScans() {
    const confirmFn = (global.ui && global.ui.confirm)
      ? global.ui.confirm
      : (opts) => Promise.resolve(global.confirm(opts.message));

    const accepted = await confirmFn({
      title: 'Stop all scans',
      message: 'Stop every running scan?',
      tone: 'danger',
      confirmLabel: 'Stop all',
    });
    if (!accepted) return;

    try {
      await global.api.postJson('/scan/stop-all', {});
      global.toast.success('Stop signal sent to all scans');
    } catch (error) {
      global.toast.error('Error: ' + error.message);
    }
  }

  // ── Scan display names ──────────────────────────────────────────────────
  //
  // The map and its accessor live in `services/activity-feed.js`, because the
  // Activity page labels the same scans and a second copy would eventually
  // disagree about one of them — "full_scan" rendering as "Full Scan" on one
  // surface and raw on the other. Re-exported under the local name so the
  // active-scans panel and this module's own exports are unchanged.

  const SCAN_TYPE_DISPLAY_NAMES = global.ActivityFeed.SCAN_TYPE_DISPLAY_NAMES;

  function scanDisplayName(type) {
    return global.ActivityFeed.scanDisplayName(type);
  }

  // ── Active scans ────────────────────────────────────────────────────────

  /**
   * Render a scan percentage for a text label.
   *
   * progress_service returns real decimals: one artist's share of a full scan
   * is 100/total_artists, so on a large library the first artists are a fraction
   * of a percent. Truncating to an integer is what made the status bar sit on
   * "0%" while the scan was working, so anything inside (0, 1) shows as "<1%".
   * Progress BARS must keep using the raw number for their width.
   * Kept identical to the copy in main.js — do not let them drift.
   */
  function formatScanPercent(pct) {
    const value = Number(pct) || 0;
    if (value > 0 && value < 1) return '<1%';
    return `${Math.round(value)}%`;
  }

  function updateScanStatusBar(active) {
    const line = document.getElementById('scanStatusLine');
    const icon = document.getElementById('scanStatusIcon');
    if (!line || !icon) return;

    // `setScanBarActive` is owned by main.js because the same bar is written
    // from two places (this poll on the dashboard, the global SSE stream
    // everywhere else). Both must agree on what "active" looks like, or the
    // pill and the hairline would depend on which writer ran last.
    const barApi = global.popularr || {};
    const setActive = typeof barApi.setScanBarActive === 'function'
      ? barApi.setScanBarActive
      : () => {};

    // ⚠️ The HEADER DOT is a second surface for the same fact, so it is written
    // here too. main.js's own writer bails out on the dashboard (it checks for
    // `#dashboardFlags`) because THIS poll owns the bar, so without this call
    // the dot would simply never light on the page the user starts from.
    if (typeof barApi.setHeaderScanDot === 'function') {
      barApi.setHeaderScanDot(!!(active && active.length));
    }

    if (!active || !active.length) {
      line.textContent = 'Idle — no scan running';
      icon.className = 'scan-status-idle';
      icon.innerHTML = '<i class="bi bi-circle"></i>';
      setActive(document.getElementById('scanStatusBar'), false, 0);
      return;
    }

    const scan = active[0];
    const pct = Math.min(scan.percent_complete ?? scan.progress ?? 0, 100);
    const stage = scan.current_stage ? ` · ${scan.current_stage}` : '';
    line.textContent = `${scanDisplayName(scan.scan_type)} — ${formatScanPercent(pct)}${stage}` +
      (scan.current_item ? ` · ${scan.current_item}` : '');
    icon.className = 'scan-status-active';
    icon.innerHTML = '<i class="bi bi-activity"></i>';
    setActive(document.getElementById('scanStatusBar'), true, pct);
  }

  /**
   * Build the "artists skipped / abandoned" banner.
   *
   * The full-scan orchestrator records per-artist failures and budget
   * abandons on the progress row (scan.abandoned_artists). Surfacing them
   * lets the operator investigate instead of the scan silently moving past
   * a hung artist.
   *
   * Now DISMISSIBLE — see the "Dismissible dashboard alerts" block above for
   * why the acknowledgement is keyed on a content fingerprint rather than a
   * flag. Returns '' for a dismissed set, which is what keeps the poll from
   * undoing the dismissal five seconds later.
   */
  function abandonedBanner(scan) {
    const entries = Object.entries(scan.abandoned_artists || {});
    if (!entries.length) return '';

    const alertId = abandonedFingerprint(scan);
    if (isAlertDismissed(alertId)) return '';

    const rows = entries.map(([artistName, records]) => {
      const recs = Array.isArray(records) ? records : [];
      const reasons = recs.map((r) => {
        const reason = r && r.reason ? String(r.reason) : 'unknown';
        const tag = r && r.abandoned
          ? '<span class="badge bg-warning text-dark ms-1">abandoned</span>'
          : '<span class="badge bg-danger ms-1">failed</span>';
        return `<div class="ms-2 small">${tag} <code>${esc(reason)}</code></div>`;
      }).join('');
      return `<div class="mb-1">
        <i class="bi bi-exclamation-triangle-fill text-warning me-1"></i>
        <strong>${esc(artistName)}</strong>${reasons}</div>`;
    }).join('');

    return `<div class="alert alert-warning py-2 px-3 mb-2" style="font-size:.85rem;"
        data-alert-id="${escapeAttr(alertId)}">
      <button type="button" class="btn-close js-dismiss-alert float-end ms-2"
              aria-label="Dismiss this alert" title="Dismiss"></button>
      <div class="fw-semibold mb-1">
        <i class="bi bi-hourglass-split me-1"></i>Artists skipped / abandoned — investigate</div>
      ${rows}
      <div class="text-muted small mt-1">These artists were abandoned after the
      per-artist time budget or raised an error; their tracks were not fully scanned.</div>
    </div>`;
  }

  /**
   * Push scan-state changes instead of waiting for the idle poll.
   *
   * The dashboard used to poll every 60s while nothing was running. A V2
   * preview/apply can begin and finish inside that window, so the card never
   * appeared even though the job was in ``scan_states``. The SSE endpoint
   * already publishes every progress change, so use it as a wake-up signal and
   * let ``updateActiveScans`` fetch the same authoritative payload.
   */
  function startScanProgressStream() {
    if (!global.EventSource) return;
    try {
      const stream = new global.EventSource('/api/scan-progress/stream');
      stream.onmessage = function () {
        updateActiveScans();
      };
    } catch (_error) {
      /* Polling remains the fallback. */
    }
  }

  async function updateActiveScans() {
    let data;
    try {
      data = await global.api.getJson(`/api/scan-progress?_ts=${Date.now()}`);
    } catch (_error) {
      return;
    }

    const active = data.active_scans || [];
    updateScanStatusBar(active);

    // ── Adaptive poll pace ─────────────────────────────────────────────
    // Fast while something is running (progress moves, the user is watching),
    // slow when the library is idle (nothing can change on its own). Set from
    // here because this response is the authoritative answer to "is anything
    // happening" — the other three endpoints cannot tell you that.
    if (statusPoller) {
      const busy = active.some((scan) => scan && scan.is_running);
      statusPoller.setInterval(busy ? STATUS_POLL_MS : STATUS_POLL_IDLE_MS);
    }

    // ── The scanner card's two states ──────────────────────────────────
    //
    // Idle: a line of reassurance and one action. Scanning: the progress and
    // the two controls that apply to a running scan. ONE card toggled, not two
    // — two would need this function to keep them in sync and would double the
    // empty-state surface.
    //
    // ⭐ A NAVIDROME IMPORT IS NOT A SCAN, SO IT MUST NOT TAKE THE BUTTON.
    //
    // ``navidrome_scan`` is in progress_service.SCAN_TYPES, so a running IMPORT
    // publishes an ``active_scans`` entry with ``is_running: true``. Treating
    // that as "a scan is running" hid the Start Scan button for the whole
    // import — the reported "when a Navidrome import is happening, the start
    // scan button on the dashboard isn't available to press".
    //
    // It is also self-defeating: ``services/scan-preflight.js`` exists precisely
    // to offer "cancel the running scan and start the new one", and it can only
    // ask once the button is reachable. Hiding the button removed the only way
    // to reach that prompt.
    //
    // So an import keeps the button and shows its progress beside it. A REAL
    // scan still swaps the card to its active state.
    const IMPORT_ONLY_TYPES = new Set(['navidrome_scan']);
    const realScans = active.filter(
      (s) => s && s.is_running && !IMPORT_ONLY_TYPES.has(String(s.scan_type || ''))
    );
    const running = realScans[0] || null;
    // An import is still SHOWN, just not in place of the Start button.
    const importRunning = active.find(
      (s) => s && s.is_running && IMPORT_ONLY_TYPES.has(String(s.scan_type || ''))
    ) || null;
    const idleState = document.getElementById('scannerIdleState');
    const activeState = document.getElementById('scannerActiveState');
    const stateLabel = document.getElementById('scannerState');

    if (idleState) idleState.classList.toggle('d-none', !!running);
    // ⭐ The progress block stays visible for an IMPORT too — otherwise the
    // import's progress would disappear along with the button, and the card
    // would claim "Idle" while a scan of the library was still running.
    if (activeState) activeState.classList.toggle('d-none', !(running || importRunning));
    if (stateLabel) {
      // "Scanning Library", not just "Active" — the heading names WHAT is
      // running, which is the fact the old badge could not carry.
      if (running) stateLabel.textContent = `Scanning ${scanDisplayName(running.scan_type)}`;
      else if (importRunning) stateLabel.textContent = 'Importing from Navidrome';
      else stateLabel.textContent = 'Idle';
    }

    const panel = document.getElementById('activeScansPanel');
    const body = document.getElementById('activeScansBody');
    if (!panel || !body) return;

    if (!active.length) {
      panel.style.display = 'none';
      return;
    }

    panel.style.display = '';
    body.innerHTML = active.map((scan) => {
      const pct = Math.min(scan.percent_complete ?? scan.progress ?? 0, 100);
      const stage = scan.current_stage
        ? `<span class="badge bg-info ms-2" style="font-size:0.7rem;">${esc(scan.current_stage)}</span>`
        : '';
      const message = scan.message
        ? `<span class="text-muted small ms-2">${esc(scan.message)}</span>`
        : '';
      const currentItem = scan.current_item
        ? `<div class="small text-muted mb-1 text-truncate" style="max-width:600px;">${esc(scan.current_item)}</div>`
        : '';

      // Elapsed time is what the old per-engine pollers showed and this panel
      // dropped when it replaced them. formatElapsed is the suffix formatter
      // written for those pollers (" — 3m 20s"), so it is wired back in here
      // rather than left behind as an export with no caller.
      //
      // ⚠️ Keep comments OUT of the template literal below: it contains
      // backticks of its own, so a stray one in prose half-closes the string.
      const elapsed = formatElapsed(scan.elapsed_seconds);

      return `
        <div class="mb-2">
          ${abandonedBanner(scan)}
          <div class="d-flex justify-content-between align-items-center mb-1 gap-2">
            <span class="flex-grow-1 min-w-0">
              <i class="bi bi-activity me-1"></i>
              <strong>${esc(scanDisplayName(scan.scan_type))}</strong>${stage}${message}
              <span class="text-muted small">${esc(elapsed)}</span>
            </span>
            <span class="text-nowrap">
              <span class="small text-muted me-2">${esc(String(scan.processed_items ?? 0))}/${esc(String(scan.total_items ?? '?'))}</span>
              ${stopOneButton(scan)}
            </span>
          </div>
          ${currentItem}
          <div class="progress" style="height:8px;" role="progressbar"
               aria-valuenow="${Math.round(pct)}" aria-valuemin="0" aria-valuemax="100"
               aria-label="${esc(scanDisplayName(scan.scan_type))} progress">
            <div class="progress-bar progress-bar-striped progress-bar-animated bg-success"
                 style="width:${pct}%;"></div>
          </div>
        </div>`;
    }).join('');
  }

  /**
   * The per-scan Stop control for one progress row.
   *
   * ⭐ WHY PER-ROW. "Stop all" was the only control, so stopping one of two
   * running scans meant killing both. The scan_type is the identifier the
   * RUNNING scan reads, so it goes straight into the endpoint.
   *
   * ⚠️ A STOP IS A GRACEFUL REQUEST. The scan checks the flag between items, so
   * the row does not vanish immediately — the button is disabled and relabelled
   * rather than removed, or the click would look like it did nothing.
   */
  // Maintenance jobs that publish progress but do not consume stop flags.
  const NON_STOPPABLE_SCAN_TYPES = new Set([
    'star_resync',
    'genre_resync',
    'genre_playlist_resync',
    'genre_playlist_resync_preview',
    'rating_v2_preview',
    'rating_v2_apply',
  ]);

  function stopOneButton(scan) {
    const scanType = String(scan.scan_type || '').trim();
    if (!scanType || NON_STOPPABLE_SCAN_TYPES.has(scanType)) return '';
    return `<button type="button"
              class="btn btn-sm btn-outline-danger py-0 px-2"
              style="font-size:0.72rem;"
              data-scan-action="stop"
              data-scan-type="${esc(scanType)}"
              aria-label="Stop ${esc(scanDisplayName(scanType))}">
              <i class="bi bi-stop-fill me-1" aria-hidden="true"></i>Stop
            </button>`;
  }

  /**
   * Stop ONE scan, leaving everything else running.
   *
   * Delegated from the panel so a re-render (every poll) does not need to
   * re-bind anything: the button markup is regenerated each tick.
   */
  async function stopSingleScan(button) {
    const scanType = String(button && button.dataset ? button.dataset.scanType : '').trim();
    if (!scanType) return;

    const label = scanDisplayName(scanType);
    const confirmFn = (global.ui && global.ui.confirm)
      ? global.ui.confirm
      : (opts) => Promise.resolve(global.confirm(opts.message));
    const accepted = await confirmFn({
      title: `Stop ${label}`,
      message: `Stop ${label} only? Other scans keep running.`,
      tone: 'danger',
      confirmLabel: 'Stop',
    });
    if (!accepted) return;

    button.disabled = true;
    const original = button.innerHTML;
    button.innerHTML = '<i class="bi bi-hourglass-split me-1" aria-hidden="true"></i>Stopping…';
    try {
      const data = await global.api.postJson('/scan/stop-one', { scan_type: scanType });
      if (!data || data.success !== true) {
        throw new Error((data && data.error) || 'Stop failed');
      }
      global.toast.success(`${label} stop requested`);
    } catch (error) {
      global.toast.error('Error: ' + error.message);
      button.disabled = false;
      button.innerHTML = original;
    }
  }

  /**
   * Start the dedicated Essentia scan from the dashboard.
   *
   * /api/essentia/run without `force` loops through the tracks that have no
   * mood or no essentia data yet — the same endpoint the scan sheet's
   * Essentia type posts to.
   */
  async function runDashboardEssentiaScan() {
    const button = document.getElementById('dashboardEssentiaBtn');
    const original = button ? button.innerHTML : '';
    if (button) {
      button.disabled = true;
      button.innerHTML = '<i class="bi bi-hourglass-split me-1" aria-hidden="true"></i>Starting…';
    }
    try {
      const data = await global.api.postJson('/api/essentia/run', {});
      if (!data || data.success !== true) {
        throw new Error((data && data.error) || 'Could not start the Essentia scan');
      }
      global.toast.success('Essentia scan started');
      updateActiveScans();
    } catch (error) {
      global.toast.error('Error: ' + error.message);
    } finally {
      if (button) {
        button.disabled = false;
        button.innerHTML = original;
      }
    }
  }

  // ── Recent scans ────────────────────────────────────────────────────────
  //
  // ⭐ THE FEED ITSELF LIVES IN `services/activity-feed.js` NOW, because the
  // Activity page renders the same three feeds and a second copy of a renderer
  // is how two surfaces start disagreeing about the same scan. The grouping,
  // the timestamp formatting, the scan-type labels and the row markup all moved
  // there; what stays here is the part that is about THIS page — which element
  // the rows go into, and the "Needs Review" TAB that appears and disappears
  // with the count.
  //
  // The two wrappers below keep the local names so the pollers and the exports
  // at the bottom of this file are untouched.

  const parseScanTimestamp = (ts) => global.ActivityFeed.parseScanTimestamp(ts);
  const formatScanTimestamp = (ts) => global.ActivityFeed.formatScanTimestamp(ts);
  const groupRecentScans = (scans) => global.ActivityFeed.groupRecentScans(scans);

  function renderRecentScans(scans) {
    // The container is looked up HERE, not inside the shared module: this card's
    // element id is a property of the dashboard, and the Activity page has its
    // own.
    global.ActivityFeed.renderScansInto(
      document.getElementById('recent-scans-body'),
      scans,
      'No recent scan history.'
    );
  }

  /**
   * Alias used by the pending-approval flow below, which rebuilds the list.
   * Kept as a named function so the intent reads at the call site.
   */
  function renderPendingApprovalInto(container, albums) {
    global.ActivityFeed.renderApprovalsInto(container, albums, 'Nothing needs review.');
  }

  // ── Recently Added: play an album ───────────────────────────────────────

  /**
   * Play an album from the Recently Added feed.
   *
   * The tracklist comes from GET /api/album/tracklist, which is the endpoint
   * the album page already uses — so this needs no new API and cannot drift
   * from what the album page shows. Its rows are
   * ``{track_id, position, title, artist}``; Player.playQueue wants
   * ``{id, title, artist, albumArtUrl}``, so the id is renamed here.
   *
   * ⭐ DELEGATED from the list container rather than bound per button. The
   * Recently Added pane is SERVER-RENDERED, so its buttons exist before this
   * module runs — but the tab can be re-rendered by a navigation and a
   * per-button listener would then be lost. One listener on the ancestor
   * survives any innerHTML replacement.
   *
   * The album is passed through ``data-`` attributes, not an inline onclick:
   * album names routinely contain apostrophes, which would terminate a JS
   * string literal in the attribute and produce a syntax error on the page.
   */
  async function playRecentAlbum(button) {
    const artist = button.dataset.artist || '';
    const album = button.dataset.album || '';
    if (!artist || !album) return;

    if (!global.Player || typeof global.Player.playQueue !== 'function') {
      global.toast.error('The player is unavailable on this page.');
      return;
    }

    const restore = global.buttonState
      ? global.buttonState.setBusy(button, '')
      : function () {};

    try {
      const params = new URLSearchParams({ artist, album });
      const data = await global.api.getJson(`/api/album/tracklist?${params}`);
      const tracks = (data && data.tracklist) || [];

      if (!tracks.length) {
        // An empty album is a real state (every track failed to import), and
        // silently playing nothing reads as a broken button.
        global.toast.warning(`No playable tracks on "${album}".`);
        return;
      }

      global.Player.playQueue(tracks.map((t) => ({
        id: t.track_id,
        title: t.title || '',
        artist: t.artist || artist,
        // The same art URL the row already loaded, so the player reuses the
        // browser cache instead of requesting it a second time.
        albumArtUrl: `/api/album/${global.encodePathSegment(artist)}/${global.encodePathSegment(album)}/art?s=160`,
      })));
    } catch (error) {
      global.toast.error(`Could not play "${album}": ${error.message}`);
    } finally {
      restore();
    }
  }

  function initRecentlyAddedActions() {
    const pane = document.getElementById('recentAddedPane');
    if (!pane) return;
    pane.addEventListener('click', (event) => {
      const button = event.target.closest('.js-play-album');
      if (!button || !pane.contains(button)) return;
      // The button sits BESIDE the album link, not inside it (a <button> in an
      // <a> is invalid HTML), but stop the event anyway so a future markup
      // change that nests them cannot start navigating as well as playing.
      event.preventDefault();
      playRecentAlbum(button);
    });
  }

  // ── Needs Metadata Approval ─────────────────────────────────────────────

  let lastPendingApprovalPayload = null;

  /**
   * Render the albums whose scan recommendations are still awaiting a decision.
   *
   * ⭐ THE LIST IS A WORK QUEUE, NOT A LOG. An album leaves it by itself once
   * its review is saved or DISCARDED, because both paths clear the stash the
   * scan wrote (`tracks.pending_mb_updates`) — so there is nothing to re-scan
   * and no "approved" bookkeeping to keep in sync here.
   */
  function renderCoverRetryTriage(triage) {
    const backlog = Number(triage && triage.retry_backlog) || 0;
    const incomplete = !!(triage && triage.cover_incomplete);
    if (!backlog && !incomplete) return '';
    const detail = backlog
      ? `${backlog} cover lookup${backlog === 1 ? '' : 's'} awaiting retry`
      : 'Last cover pass was incomplete';
    return `
      <a href="/cover-retries"
         class="list-group-item list-group-item-action bg-transparent border-secondary d-flex justify-content-between align-items-center gap-2 p-2">
        <div class="min-w-0">
          <div class="fw-bold text-truncate text-light" style="font-size: 0.9rem;">
            <i class="bi bi-arrow-repeat me-1 text-warning" aria-hidden="true"></i>Cover detection retries
          </div>
          <div class="text-muted text-truncate" style="font-size: 0.8rem;">${esc(detail)}</div>
        </div>
        <div class="flex-shrink-0 text-end">
          <span class="badge bg-warning text-dark">${esc(String(backlog || '!'))}</span>
          <div class="text-muted extra-small mt-1">Review</div>
        </div>
      </a>`;
  }

  function renderPendingApproval(albums, triage) {
    const tabItem = document.getElementById('pendingApprovalTabItem');
    const tabBtn = document.getElementById('pendingApprovalTab');
    const body = document.getElementById('pending-approval-body');
    const countEl = document.getElementById('pending-approval-count');
    if (!body) return;

    const list = albums || [];
    const n = list.length;
    const triageHtml = (typeof renderCoverRetryTriage === 'function')
      ? renderCoverRetryTriage(triage)
      : '';
    const total = n + (triageHtml ? 1 : 0);
    if (tabItem) {
      if (total) tabItem.classList.remove('d-none');
      else tabItem.classList.add('d-none');
    }
    if (countEl) countEl.textContent = String(total);

    if (!total) {
      // Hide the TAB, not a card: an always-visible "Needs Review 0" is a
      // permanent nag on a library that has nothing to review.
      body.innerHTML = '';
      // If the user was sitting on this tab when the last item was cleared
      // (saving an album does exactly that), leaving them on a now-hidden pane
      // shows a blank card with no way back. Move them to the first tab.
      if (tabBtn && tabBtn.classList.contains('active')) {
        const first = document.querySelector('#recentHistoryTabs .nav-link');
        const Tab = global.bootstrap && global.bootstrap.Tab;
        if (first && Tab) Tab.getOrCreateInstance(first).show();
      }
      return;
    }

    // ⭐ The ROW markup comes from the shared module so the Activity page renders
    // an identical row. What stays here is the tab logic above — hiding and
    // revealing "Needs Review" is a property of this card's tab strip, not of
    // the feed. (An earlier inline copy of this markup lived here; see
    // services/activity-feed.js for why two copies is the thing to avoid.)
    if (n) {
      renderPendingApprovalInto(body, list);
      if (triageHtml) body.insertAdjacentHTML('beforeend', triageHtml);
    } else {
      body.innerHTML = triageHtml;
    }
  }

  async function updatePendingApproval() {
    try {
      const data = await global.api.getJson('/api/metadata/pending-recommendations?limit=50');
      const triage = {
        retry_backlog: Number(data.retry_backlog) || 0,
        cover_incomplete: !!data.cover_incomplete,
        rescan_held: !!data.rescan_held,
      };
      const payload = JSON.stringify({ albums: data.albums || [], triage });
      // Skip the re-render when nothing changed — this runs on the same 5s
      // poll as the rest of the dashboard and the list is usually static.
      if (payload === lastPendingApprovalPayload) return;
      lastPendingApprovalPayload = payload;
      renderPendingApproval(data.albums || [], triage);
    } catch (_error) {
      /* transient: leave the last good list in place */
    }
  }

  async function updateRecentScans() {
    try {
      // ⚠️ `/api/recent-scans`, NOT `/api/scans/recent`.
      //
      // The order is reversed, which reads like a typo but is the path the
      // route has always had (``routes/scan_routes/api.py``) and the one the
      // LIVE tree's dashboard also calls. The rebuilt tree asked for the other
      // spelling for its whole life, so this poll 404'd every 5 seconds.
      //
      // ⚠️ It was invisible because the catch below is bare: the 404 was
      // swallowed, the poller kept running, and the server-rendered initial
      // list stayed on screen — so the panel looked like it worked while never
      // updating. ``test_api_paths_are_served`` now compares every path the
      // scripts call against the route table so this cannot recur silently.
      const data = await global.api.getJson('/api/recent-scans?limit=25');
      const payload = JSON.stringify(data.scans || []);
      // Skip the re-render when nothing changed — this runs every 5s and the
      // list is usually static.
      if (payload === lastRecentScansPayload) return;
      lastRecentScansPayload = payload;
      renderRecentScans(data.scans || []);
    } catch (_error) {
      /* transient */
    }
  }

  // ── Upcoming releases ───────────────────────────────────────────────────

  function renderFilterButtons() {
    const container = document.getElementById('upcomingTableFilters');
    if (!container) return;
    container.querySelectorAll('[data-table-filter]').forEach((btn) => {
      btn.classList.toggle('active', btn.dataset.tableFilter === tableFilter);
    });
  }

  function setUpcomingTableFilter(filter) {
    tableFilter = filter || 'all';
    try {
      sessionStorage.setItem('dashboardTableFilter', tableFilter);
    } catch (_e) {
      /* private browsing */
    }
    renderFilterButtons();
    loadUpcomingReleasesTable();
  }

  async function loadUpcomingReleasesTable() {
    const desktop = document.getElementById('upcomingTableWrap');
    const mobile = document.getElementById('upcoming-releases-carousel');
    if (!desktop && !mobile) return;

    // Loading state. Without it the card is blank until the fetch resolves,
    // which reads as "no releases" rather than "still loading".
    if (desktop) {
      desktop.innerHTML =
        '<div class="text-center py-4 text-muted small">' +
        '<span class="spinner-border spinner-border-sm me-2" aria-hidden="true"></span>' +
        'Loading releases…</div>';
    }

    try {
      // Delegated to UpcomingReleasesService so the dashboard table and the
      // dedicated page share one fetch + render path.
      const data = await global.UpcomingReleasesService.fetchReleases({
        filter: tableFilter,
        include_queue: true,
        limit: 50,
        page: 1,
        // ⚠️ The card is 50 rows. Future-first alone showed months of upcoming
        // releases and NOTHING from the last few weeks ("it's not showing the
        // last 3 weeks"), so the card asks for both halves.
        split: 'recent',
      });
      const opts = { emptyMessage: 'No upcoming releases found.' };
      // TWO presentations of ONE fetch: a sortable table at lg+, and a
      // horizontal ribbon below it. They used to share the animated
      // accordion renderer, which is why the phone got an accordion inside a
      // vertically-scrolling page — the swipe moved the page, not the list.
      if (desktop) {
        global.UpcomingReleasesService.renderTable('upcomingTableWrap', data.releases || [], opts);
      }
      if (mobile) {
        global.UpcomingReleasesService.renderCarousel('upcoming-releases-carousel', data.releases || [], opts);
      }
    } catch (error) {
      const msg =
        `<div class="text-center py-4 text-danger small">Error loading releases: ${esc(error.message)}</div>`;
      if (desktop) desktop.innerHTML = msg;
      if (mobile) mobile.innerHTML = msg;
    }
  }

  // ── Recently Added / Recent Scans tabs ──────────────────────────────────
  //
  // The two historical lists share ONE card (see dashboard.html), so the tab
  // choice is remembered — same sessionStorage pattern as dashboardTableFilter
  // below — or every reload would bounce the user back to "Recently Added".
  //
  // Switching goes through Bootstrap's own Tab API rather than flipping
  // classes: hand-toggling `.active` would desync the panes from the buttons'
  // aria-selected state and from the fade transition.
  const RECENT_TAB_KEY = 'dashboardRecentTab';
  const RECENT_TAB_HINTS = {
    recentAddedPane: 'Last 14 days',
    recentScansPane: 'Latest first',
    pendingApprovalPane: 'Not yet applied',
  };

  function initRecentHistoryTabs() {
    const tabs = document.getElementById('recentHistoryTabs');
    if (!tabs) return;

    const hint = document.getElementById('recentHistoryHint');
    const paneOf = (target) => String(target || '').replace('#', '');
    const setHint = (target) => {
      if (hint) hint.textContent = RECENT_TAB_HINTS[paneOf(target)] || '';
    };

    let stored = null;
    try {
      stored = sessionStorage.getItem(RECENT_TAB_KEY);
    } catch (_e) {
      /* private browsing */
    }
    if (stored) {
      const btn = tabs.querySelector(`[data-bs-target="#${stored}"]`);
      const Tab = global.bootstrap && global.bootstrap.Tab;
      if (btn && Tab) Tab.getOrCreateInstance(btn).show();
    }

    tabs.addEventListener('shown.bs.tab', (event) => {
      const target = event.target && event.target.getAttribute('data-bs-target');
      setHint(target);
      try {
        sessionStorage.setItem(RECENT_TAB_KEY, paneOf(target));
      } catch (_e) {
        /* quota / private browsing */
      }
    });

    // The hint must match whichever tab is active AFTER the restore above.
    const activeBtn = tabs.querySelector('.nav-link.active');
    setHint(activeBtn && activeBtn.getAttribute('data-bs-target'));
  }

  // ── Queue processor health ──────────────────────────────────────────────
  //
  // The Downloads page and the Config page both draw a "Download Queue
  // Processor" card with a Restart button. The DASHBOARD — the page the
  // operator actually leaves open — said nothing at all, so a processor that
  // had stopped could sit there refusing to process anything, indefinitely,
  // with the only evidence on a page nobody was looking at.
  //
  // Same endpoint (`/api/queue-processor/status`), same verdict, same action as
  // that card. Only the presentation differs:
  //
  //   * nothing at all while the processor is healthy — a permanent green
  //     "running" banner on every dashboard load is noise, and
  //   * an alert with a Restart button when it is stopped.
  //
  // A FAILED fetch also draws nothing. `api.getJson` throws, and this is one of
  // several endpoints the page needs; if it is unreachable the page is visibly
  // broken already and a second red box about it adds nothing.

  async function updateQueueProcessorAlert() {
    const host = document.getElementById('queueProcessorAlert');
    const serviceHost = document.getElementById('searchServiceAlert');
    const discardedHost = document.getElementById('discardedDownloadsAlert');
    const summaryHost = document.getElementById('queueSummaryStrip');
    const schedulerHost = document.getElementById('schedulerAlert');
    const diskHost = document.getElementById('diskSpaceAlert');
    if (
      !host && !serviceHost && !discardedHost && !summaryHost
      && !schedulerHost && !diskHost
    ) {
      return;
    }

    let data;
    try {
      data = await global.api.getJson('/api/queue-processor/status');
    } catch (_error) {
      return;
    }
    renderQueueProcessorAlert(host, data);
    renderSearchServiceAlert(serviceHost, data);
    renderSchedulerAlert(schedulerHost, data);
    renderDiskSpaceAlert(diskHost, data);
    renderDiscardedDownloadsAlert(discardedHost, data);
    renderQueueSummary(summaryHost, data);
  }

  /**
   * Disk-space alert for the music and downloads volumes.
   *
   * Nothing used to watch these. A full volume does not fail cleanly: imports
   * copy a file, the tag write truncates, and the track is left half-written
   * — which then reads as a metadata bug in some unrelated subsystem.
   *
   * Only `warn`/`critical` draw anything, and the dismissal key includes the
   * rounded percentage so a worsening volume re-surfaces.
   */
  function renderDiskSpaceAlert(host, data) {
    if (!host) return;
    const disk = (data && data.disk_space) || {};
    const level = String(disk.level || 'unknown');
    if (!disk.known || (level !== 'warn' && level !== 'critical')) {
      host.innerHTML = '';
      host.classList.add('d-none');
      return;
    }

    const percent = Number(disk.worst_percent);
    const alertId = `disk-space|${level}|${percent.toFixed(0)}`;
    if (isAlertDismissed(alertId)) {
      host.innerHTML = '';
      host.classList.add('d-none');
      return;
    }

    // Name the volume that is actually short, not just "disk is low".
    const short = ((disk.volumes) || [])
      .filter((v) => v && v.known && Number(v.free_percent) <= Number(disk.warn_percent))
      .map((v) => `${v.label} (${Number(v.free_percent).toFixed(1)}% free)`)
      .join(', ');

    const critical = level === 'critical';
    host.classList.remove('d-none');
    host.innerHTML = `
      <div class="alert ${critical ? 'alert-danger' : 'alert-warning'} py-2 px-3 mb-3"
           style="font-size:.85rem;" data-alert-id="${escapeAttr(alertId)}">
        <button type="button" class="btn-close js-dismiss-alert float-end ms-2"
                aria-label="Dismiss"></button>
        <div class="fw-semibold">
          <i class="bi bi-hdd me-1"></i>${critical ? 'Disk space critically low' : 'Disk space is running low'}
        </div>
        <div class="small mt-1">
          ${esc(short || `${percent.toFixed(1)}% free`)}.
          Imports and tag writes can fail or truncate when a volume fills.
        </div>
      </div>`;
  }

  /**
   * Background-scheduler alert.
   *
   * `scheduler` describes the APScheduler that owns EVERY background job —
   * library sync, playlist maintenance, missing-releases, the queue watchdog.
   * The processor alert next to it only covers one job, so a dead scheduler
   * previously read as "queue is fine, everything is fine".
   *
   * Quiet when the scheduler is running with jobs registered, and quiet when it
   * is not initialised in THIS process at all (a split deployment where the
   * web process never built one is normal, not an outage).
   */
  function renderSchedulerAlert(host, data) {
    if (!host) return;
    const scheduler = (data && data.scheduler) || {};
    if (!scheduler.available || scheduler.running) {
      host.innerHTML = '';
      host.classList.add('d-none');
      return;
    }

    const alertId = `scheduler|${scheduler.reason || 'stopped'}`;
    if (isAlertDismissed(alertId)) {
      host.innerHTML = '';
      host.classList.add('d-none');
      return;
    }

    host.classList.remove('d-none');
    host.innerHTML = `
      <div class="alert alert-danger py-2 px-3 mb-3" style="font-size:.85rem;"
           data-alert-id="${escapeAttr(alertId)}">
        <button type="button" class="btn-close js-dismiss-alert float-end ms-2"
                aria-label="Dismiss"></button>
        <div class="fw-semibold">
          <i class="bi bi-calendar-x me-1"></i>Background jobs are not running
        </div>
        <div class="small mt-1">
          ${esc(scheduler.reason || 'The scheduler is not running.')}
          Scheduled scans, imports and playlist maintenance will not run until it is.
        </div>
      </div>`;
  }

  /**
   * Discarded-download alert.
   *
   * A rejected download is DELETED and its queue row returns to `queued`, so
   * `failure_reason` is overwritten within minutes — the live queue can never
   * show why. The rejection log outlives that, and this is the only place the
   * operator would notice a systematic problem (a wrong release matched for a
   * whole album, say) rather than a one-off bad candidate.
   *
   * Dismissal is keyed on the TOTAL, like the scan alerts: acknowledging "12
   * discarded" must not hide the fact that it grew to 40.
   */
  function renderDiscardedDownloadsAlert(host, data) {
    if (!host) return;
    const rejections = (data && data.rejections) || {};
    const total = Number(rejections.total) || 0;
    if (!rejections.known || total <= 0) {
      host.innerHTML = '';
      host.classList.add('d-none');
      return;
    }

    const alertId = `discarded-downloads|${total}`;
    if (isAlertDismissed(alertId)) {
      host.innerHTML = '';
      host.classList.add('d-none');
      return;
    }

    const topReason = String(rejections.top_reason || '').replace(/_/g, ' ');
    const topCount = Number(rejections.top_count) || 0;
    const items = Number(rejections.items_affected) || 0;

    // "283 files" alone is alarming but not actionable. The queue-item count
    // says whether this is one bad album or hundreds of unrelated rejects.
    const scope = items > 0
      ? ` across ${items} queue item${items === 1 ? '' : 's'}`
      : '';

    const reasons = Array.isArray(rejections.reasons) ? rejections.reasons : [];
    const breakdown = reasons.length
      ? reasons.map((r) => `${String(r.reason || '').replace(/_/g, ' ')} (${Number(r.count) || 0})`).join(' · ')
      : (topReason && topCount ? `${topReason} (${topCount})` : '');

    host.classList.remove('d-none');
    host.innerHTML = `
      <div class="alert alert-warning py-2 px-3 mb-3" style="font-size:.85rem;"
           data-alert-id="${escapeAttr(alertId)}">
        <button type="button" class="btn-close js-dismiss-alert float-end ms-2"
                aria-label="Dismiss"></button>
        <div class="fw-semibold">
          <i class="bi bi-x-octagon me-1"></i>${total} downloaded file${total === 1 ? '' : 's'} discarded${scope}
        </div>
        <div class="small mt-1">
          Deleted after verification failed, so the queue row was not marked failed.
          ${breakdown ? esc(breakdown) : ''}
        </div>
        <div class="mt-2">
          <a class="btn btn-sm btn-outline-secondary py-0 px-2" href="/downloads">
            Review discards
          </a>
        </div>
      </div>`;
  }

  /**
   * Queue summary strip: the counts the status payload already carries.
   *
   * The dashboard names the processor's health but never its WORKLOAD, so
   * "downloads are not moving" needed a trip to another page to diagnose.
   * Hidden when nothing is queued, active or failed — an all-zero row is noise.
   */
  function renderQueueSummary(host, data) {
    if (!host) return;
    const stats = (data && data.queue_stats) || {};
    const queued = Number(stats.queued) || 0;
    const active = Number(stats.active) || 0;
    const failed = Number(stats.failed) || 0;
    const ready = Number(stats.ready) || 0;
    const waiting = Number(stats.pending_release) || 0;

    if (!queued && !active && !failed && !ready && !waiting) {
      host.innerHTML = '';
      host.classList.add('d-none');
      return;
    }

    const cells = [
      ['Queued', queued, 'text-info'],
      ['Downloading', active, 'text-success'],
      ['Waiting for release', waiting, 'text-muted'],
      ['Imported', ready, 'text-success'],
      ['Failed', failed, failed > 0 ? 'text-danger' : 'text-muted'],
    ].filter(([, value]) => value > 0);

    host.classList.remove('d-none');
    host.innerHTML = `
      <div class="card shadow-sm mb-3">
        <div class="card-body py-2 px-3 d-flex flex-wrap align-items-center gap-3">
          <span class="small text-muted fw-semibold text-uppercase">
            <i class="bi bi-cloud-arrow-down me-1"></i>Download queue
          </span>
          ${cells.map(([label, value, cls]) => `
            <span class="small">
              <span class="fw-bold ${cls}">${value}</span>
              <span class="text-muted">${esc(label)}</span>
            </span>`).join('')}
          <a class="btn btn-sm btn-outline-secondary py-0 px-2 ms-auto"
             href="/downloads">Manage</a>
        </div>
      </div>`;
  }

  function renderQueueProcessorAlert(host, data) {
    if (!host) return;
    const status = String((data && data.status) || '').toLowerCase();
    if (status !== 'stopped') {
      // Running / restarting / unknown: the dashboard stays quiet.
      host.innerHTML = '';
      host.classList.add('d-none');
      return;
    }

    const auto = (data && data.auto_restart) || {};
    const notes = [];
    if (auto.enabled) {
      const count = Number(auto.restart_count) || 0;
      notes.push(
        count > 0
          ? `Auto-restart is on — restarted ${count} time${count === 1 ? '' : 's'} automatically.`
          : 'Auto-restart is on and will start a cycle automatically.'
      );
      if (auto.last_restart_iso) {
        // toLocaleString, not the raw ISO string: this is read by a human, and
        // an ISO timestamp in local time plus a "Z" is the classic way to
        // mislead.
        const when = new Date(auto.last_restart_iso);
        if (!isNaN(when.getTime())) notes.push(`Last automatic restart ${when.toLocaleString()}.`);
      }
    } else {
      notes.push('Auto-restart is turned off — use Restart Processor, or enable it in Config.');
    }

    host.classList.remove('d-none');
    host.innerHTML = `
      <div class="alert alert-danger py-2 px-3 mb-3" style="font-size:.85rem;">
        <div class="d-flex justify-content-between align-items-start gap-2">
          <div class="fw-semibold">
            <i class="bi bi-exclamation-octagon-fill me-1"></i>Download queue processor is not running
          </div>
          <button type="button" class="btn btn-sm btn-danger js-restart-queue-processor flex-shrink-0">
            <i class="bi bi-arrow-clockwise me-1"></i>Restart Processor
          </button>
        </div>
        <div class="small mt-1">${esc((data && data.message) || 'No queue cycle has run recently.')}</div>
        <div class="text-muted small mt-1">${notes.map(esc).join(' ')}</div>
      </div>`;
  }

  /**
   * Soulseek search-service outage banner.
   *
   * The queue's search breaker pauses EVERY search while Soulseek/slskd cannot
   * be reached, and that verdict is written to shared runtime state by whichever
   * process drives the queue. The dashboard only ever drew the PROCESSOR alert,
   * so a dead search service looked like a healthy queue that simply never
   * downloaded anything — the reported hour of "search service unavailable"
   * lines with nothing on screen.
   *
   * Shown only while the breaker's window is OPEN (`known && !available`).
   * An expired window means a probe is due, which is not an outage. The alert
   * id includes the window's end time, so acknowledging one outage does not
   * hide the next one.
   */
  function renderSearchServiceAlert(host, data) {
    if (!host) return;
    const service = (data && data.search_service) || {};
    if (service.warning && service.available !== false) {
      host.classList.remove('d-none');
      host.innerHTML = '<div class="alert alert-warning py-2 px-3 mb-3" style="font-size:.85rem;">'
        + '<i class="bi bi-exclamation-triangle me-1"></i>'
        + esc(service.warning) + '</div>';
      return;
    }
    if (!(service.known && service.available === false)) {
      host.innerHTML = '';
      host.classList.add('d-none');
      return;
    }

    const alertId = `search-service|${service.reason || 'unavailable'}|${service.paused_until_iso || ''}`;
    if (isAlertDismissed(alertId)) {
      host.innerHTML = '';
      host.classList.add('d-none');
      return;
    }

    const retry = Math.max(0, Number(service.retry_in_seconds) || 0);
    const retryText = retry > 0
      ? `next connection attempt in ${Math.floor(retry / 60)}m ${retry % 60}s`
      : 'retrying shortly';
    const detail = [];
    if (service.reason) detail.push(`Reason: ${service.reason}.`);
    detail.push(`Searching is paused, so queued downloads will not start until it reconnects — ${retryText}.`);
    if (service.updated_at) {
      const since = new Date(service.updated_at);
      if (!isNaN(since.getTime())) {
        detail.push(`Outage detected ${since.toLocaleString()}.`);
      }
    }

    host.classList.remove('d-none');
    host.innerHTML = `
      <div class="alert alert-warning py-2 px-3 mb-3" style="font-size:.85rem;"
           data-alert-id="${escapeAttr(alertId)}">
        <button type="button" class="btn-close js-dismiss-alert float-end ms-2"
                aria-label="Dismiss"></button>
        <div class="fw-semibold">
          <i class="bi bi-broadcast-pin me-1"></i>Soulseek search service is unreachable
        </div>
        <div class="small mt-1">${detail.map(esc).join(' ')}</div>
        <div class="mt-2">
          <a class="btn btn-sm btn-outline-secondary py-0 px-2"
             href="/downloads">
            Open Downloads
          </a>
        </div>
      </div>`;
  }

  /**
   * Restart the queue processor from the dashboard alert.
   *
   * POSTs the same endpoint the Downloads page's button uses. The body is
   * re-rendered IN PLACE rather than through a toast: the alert is where the
   * operator is looking, and the endpoint distinguishes "re-armed the scheduled
   * job" from "started a one-off cycle" in the message it returns — information
   * a toast would throw away.
   */
  async function restartQueueProcessorFromDashboard() {
    const button = document.querySelector('.js-restart-queue-processor');
    if (button) {
      button.disabled = true;
      button.textContent = 'Restarting…';
    }

    try {
      await global.api.postJson('/api/queue-processor/restart', {});
      // The verdict needs a cycle to land, so re-read rather than trust the
      // restart response: the alert must clear because the queue moved.
      await updateQueueProcessorAlert();
    } catch (error) {
      const host = document.getElementById('queueProcessorAlert');
      if (host && !host.classList.contains('d-none')) {
        host.innerHTML = `
          <div class="alert alert-danger py-2 px-3 mb-3" style="font-size:.85rem;">
            <div class="fw-semibold">
              <i class="bi bi-exclamation-octagon-fill me-1"></i>Could not restart the queue processor
            </div>
            <div class="small mt-1">${esc(error && error.message ? error.message : String(error))}</div>
            <button type="button" class="btn btn-sm btn-danger js-restart-queue-processor mt-2">
              <i class="bi bi-arrow-clockwise me-1"></i>Try Again
            </button>
          </div>`;
      }
    }
  }

  // ── Init ────────────────────────────────────────────────────────────────

  function updateAll() {
    return Promise.all([
      updateActiveScans(),
      updateRecentScans(),
      updatePendingApproval(),
      // The queue processor has no card on this page — this is the only thing
      // that surfaces it, and it is polled alongside everything else so a
      // processor that stops WHILE the dashboard is open is picked up too.
      updateQueueProcessorAlert(),
    ]);
  }

  async function loadPhase5DryRunReady() {
    const host = document.getElementById('phase5DryRunReady');
    if (!host) return;
    try {
      const resp = await fetch('/api/phase5/dry-run/status', { cache: 'no-store' });
      const data = await resp.json().catch(() => null);
      if (!data || data.status !== 'done') return;
      host.className = 'alert alert-info shadow-sm d-flex align-items-center flex-wrap gap-2';
      host.innerHTML = '<i class="bi bi-clipboard-check"></i>'
        + '<span>Phase 5 dry run complete — ' + Number(data.tracks || 0)
        + ' tracks, ' + Number(data.material_deltas || 0) + ' material delta(s).</span>'
        + '<a class="btn btn-sm btn-outline-secondary ms-auto" href="/api/phase5/dry-run/report">'
        + '<i class="bi bi-filetype-json"></i> Report</a>'
        + '<a class="btn btn-sm btn-primary" href="/api/phase5/dry-run/report.csv">'
        + '<i class="bi bi-filetype-csv"></i> CSV</a>';
    } catch (_error) { /* no report is normal */ }
  }

  async function loadPopularityReportReady() {
    const host = document.getElementById('popularityReportReady');
    if (!host) return;
    try {
      const resp = await fetch('/api/popularity/report/latest', { cache: 'no-store' });
      const data = await resp.json().catch(() => null);
      const job = data && data.job;
      if (!job || job.status !== 'done') return;
      const kb = Number(job.bytes || 0) / 1024;
      const size = kb >= 1024 ? (kb / 1024).toFixed(1) + ' MB' : kb.toFixed(0) + ' KB';
      host.className = 'alert alert-info shadow-sm d-flex align-items-center flex-wrap gap-2';
      host.innerHTML = '<i class="bi bi-filetype-csv"></i>'
        + '<span>Popularity CSV ready — ' + Number(job.rows || 0) + ' rows, ' + size + '.</span>'
        + '<a class="btn btn-sm btn-primary ms-auto" href="'
        + esc(job.download_url || '#') + '"><i class="bi bi-download"></i> Download</a>';
    } catch (_error) {
      // No report ready is the normal state.
    }
  }

  document.addEventListener('DOMContentLoaded', function () {
    renderRecentScans((global._pd && global._pd.recentScans) || []);
    initRecentHistoryTabs();
    initRecentlyAddedActions();
    loadPopularityReportReady();
    loadPhase5DryRunReady();

    try {
      const stored = sessionStorage.getItem('dashboardTableFilter');
      if (stored) tableFilter = stored;
    } catch (_e) {
      /* private browsing */
    }

    renderFilterButtons();

    if (global.UpcomingReleasesService) {
      // Re-render after a match or queue mutation.
      global.UpcomingReleasesService.onRefresh = loadUpcomingReleasesTable;
      loadUpcomingReleasesTable();

      upcomingPoller = global.poller.create({
        interval: UPCOMING_REFRESH_MS,
        immediate: false,
        onTick: loadUpcomingReleasesTable,
      });
      upcomingPoller.start();
    }

    updateAll();
    startScanProgressStream();
    statusPoller = global.poller.create({
      // Start at the IDLE pace: `updateAll()` above has just run, and the first
      // `updateActiveScans()` reply raises the pace to 5s if a scan is running.
      // Starting fast would spend the first minute at 5s on an idle library.
      interval: STATUS_POLL_IDLE_MS,
      immediate: false,
      onTick: updateAll,
    });
    statusPoller.start();
  });

  // The sticky scan bar must clear the global player bar when it appears.
  // This used to be a 2-second DOM poll; player.js already toggles
  // `player-visible` on <body>, so the timer is unnecessary.

  global.dashboard = {
    updateAll,
    renderRecentScans,
    renderPendingApproval,
    updatePendingApproval,
    loadUpcomingReleasesTable,
    setUpcomingTableFilter,
    formatElapsed,
    scanDisplayName,
    // Alert surface — exported so a probe can drive the SHIPPED renderers
    // rather than pattern-match their markup. See
    // tests/test_dashboard_alerts.py.
    abandonedBanner,
    abandonedFingerprint,
    isAlertDismissed,
    dismissDashboardAlert,
    updateQueueProcessorAlert,
    renderQueueProcessorAlert,
    renderSearchServiceAlert,
    renderSchedulerAlert,
    renderDiskSpaceAlert,
    renderDiscardedDownloadsAlert,
    renderQueueSummary,
    restartQueueProcessorFromDashboard,
  };

  // Globals for the inline onclick handlers in dashboard.html.
  //
  // Only the two survivor families are published now. The eight scan-starer /
  // poller exports that used to sit here were removed with the functions they
  // pointed at — exporting a name for a deleted function is worse than not
  // exporting it, because `dashboard.html`'s `onclick` would then fail at
  // CLICK time with a bare ReferenceError instead of at load time.
  global.stopAllScans = stopAllScans;
  global.runDashboardEssentiaScan = runDashboardEssentiaScan;
  // Per-scan stop, delegated from the panel: the buttons are regenerated on
  // every poll, so binding per button would leak a listener each tick.
  global.stopSingleScan = stopSingleScan;
  document.addEventListener('click', function (event) {
    const button = event.target && event.target.closest
      ? event.target.closest('[data-scan-action="stop"]')
      : null;
    if (!button) return;
    event.preventDefault();
    stopSingleScan(button);
  });
  global.setUpcomingTableFilter = setUpcomingTableFilter;
  global.loadUpcomingReleasesTable = loadUpcomingReleasesTable;
})(window);

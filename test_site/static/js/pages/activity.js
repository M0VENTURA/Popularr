/* ==========================================================================
   js/pages/activity.js
   The full Activity view.

   WHAT THIS PAGE OWNS, AND WHAT IT DOES NOT
   -----------------------------------------
   The dashboard card summarises three feeds inside a single tab strip, capped
   to fit (12 albums, 25 scans, 50 reviews). This page shows the same three
   feeds STACKED with higher caps, because "View all" means the user wants
   everything at once rather than three tab clicks.

   ⭐ THE RENDERING IS NOT HERE. `services/activity-feed.js` owns the grouping,
   the labels, the timestamps and the row markup, and the dashboard card uses
   the same module — so a scan cannot render one way on this page and another
   way on the card. What lives here is only what is specific to THIS page:
   which containers the feeds go into, how many items to ask for, and the
   per-section counts.

   ⚠️ ONE POLL, NOT THREE. The three feeds are fetched in a single
   `Promise.all`, and each one is skipped when its payload is unchanged. The
   dashboard learned this the hard way: re-rendering a static list every 5
   seconds throws away the scroll position and any hover state, and on a long
   list it is visible.

   Load order:  utils/dom.js → utils/api.js → utils/poller.js → ui/toast.js →
                ui/status-badge.js → services/activity-feed.js → activity.js
   Exposes:     global.activityPage
   ========================================================================== */

(function (global) {
  'use strict';

  const REFRESH_MS = 15000;

  // Higher than the card's caps on purpose — the page exists to show what the
  // card cut off. The server clamps each endpoint to its own maximum.
  const SCAN_LIMIT = 100;
  const REVIEW_LIMIT = 200;

  let scansPayload = null;
  let reviewPayload = null;
  let poller = null;

  function byId(id) {
    return document.getElementById(id);
  }

  function setCount(id, n) {
    const el = byId(id);
    if (el) el.textContent = String(n);
  }

  // ── Tabs ────────────────────────────────────────────────────────────────

  /**
   * Open the tab named by the URL hash, and keep the URL in step as tabs change.
   *
   * A link to `#activityReviewPane` (the review queue is the one worth sharing)
   * must open there, and a reload must not drop the user back on Recently
   * Added. Bootstrap's pill events fire on the BUTTON, so the handler is
   * delegated rather than bound per tab.
   */
  function activateTabFromHash() {
    if (!global.location) return;
    const targetId = String(global.location.hash || '').replace('#', '');
    if (!targetId) return;
    const trigger = document.querySelector(`[data-bs-target="#${targetId}"]`);
    if (!trigger || !global.bootstrap || !global.bootstrap.Tab) return;
    global.bootstrap.Tab.getOrCreateInstance(trigger).show();
  }

  function rememberActiveTab(event) {
    const trigger = event && event.target;
    if (!trigger || !trigger.dataset || !trigger.dataset.bsTarget) return;
    const paneId = String(trigger.dataset.bsTarget).replace('#', '');
    if (!paneId || !global.history || !global.history.replaceState) return;
    // replaceState, not `location.hash = …`: assigning the hash would fire a
    // hashchange and re-enter activateTabFromHash for the tab already shown.
    global.history.replaceState(null, '', `#${paneId}`);
  }

  // ── Needs Review: recheck ───────────────────────────────────────────────

  /**
   * Re-run the comparison for every stashed album and auto-save the clean ones.
   *
   * ⭐ WHY THIS EXISTS. Many of the entries in this queue were stashed BEFORE the
   * auto-save rules existed, so they are waiting for a decision the app can now
   * make by itself. The server decides; this only drives the button and reports
   * what happened.
   *
   * ⚠️ THE SERVER OWNS THE THRESHOLD. "Recheck" must not mean "auto-accept
   * everything": an album whose track count cannot match the release, or that is
   * missing a lot of non-bonus tracks, still needs a human. Those come back in
   * `needs_review` and stay in the queue.
   */
  async function recheckPending() {
    const button = byId('activityRecheckBtn');
    const resultBox = byId('activity-recheck-result');
    if (!button) return;

    const confirmed = global.ui && global.ui.confirm
      ? await global.ui.confirm({
        title: 'Recheck all albums awaiting review',
        message: 'Re-run the comparison for every album in this list?',
        detail:
          'Albums that now match their release cleanly are saved automatically. '
          + 'Anything with a track-count mismatch or a lot of missing tracks '
          + 'stays here for you.',
        confirmLabel: 'Recheck',
      })
      : true;
    if (!confirmed) return;

    const original = button.innerHTML;
    button.disabled = true;
    button.innerHTML =
      '<span class="spinner-border spinner-border-sm me-1" aria-hidden="true"></span> Rechecking…';

    try {
      const data = await global.api.postJson(
        '/api/metadata/recheck-pending', {}, { timeoutMs: 300000 }
      );
      if (!data || data.success !== true) {
        throw new Error((data && data.error) || 'Recheck failed');
      }
      showRecheckResult(resultBox, data);
      // The queue changed, so reload it rather than guessing which rows went.
      reviewPayload = null;
      await loadApprovals();
    } catch (error) {
      showRecheckResult(resultBox, { error: error.message });
    } finally {
      button.disabled = false;
      button.innerHTML = original;
    }
  }

  function showRecheckResult(box, data) {
    if (!box) return;
    box.classList.remove('d-none');

    if (data && data.error) {
      box.innerHTML =
        `<div class="alert alert-danger py-2 px-3 mb-2 small">${escapeHtml(data.error)}</div>`;
      return;
    }

    const checked = Number(data.checked || 0);
    const saved = Number(data.saved || 0);
    const kept = Number(data.needs_review || 0);
    const failed = Number(data.failed || 0);

    let message =
      `Checked <strong>${checked}</strong> album(s): `
      + `<strong>${saved}</strong> saved automatically`;
    if (kept) message += `, <strong>${kept}</strong> still need${kept === 1 ? 's' : ''} review`;
    if (failed) message += `, <strong>${failed}</strong> could not be checked`;
    message += '.';

    const tone = failed ? 'warning' : (kept ? 'info' : 'success');
    // Reasons matter: "still needs review" with no reason is a nag. The server
    // returns one line per album that stayed.
    const details = (data.reasons || []).slice(0, 12).map(function (item) {
      return `<li>${escapeHtml(item.album || '')} — ${escapeHtml(item.reason || '')}</li>`;
    }).join('');

    box.innerHTML =
      `<div class="alert alert-${tone} py-2 px-3 mb-2 small">${message}`
      + (details ? `<ul class="mb-0 mt-1 ps-3">${details}</ul>` : '')
      + `<button type="button" class="btn btn-sm btn-link p-0 ms-1"
                data-action="dismiss-recheck">Dismiss</button></div>`;
  }

  function escapeHtml(value) {
    return global.escapeHtml
      ? global.escapeHtml(value)
      : String(value == null ? '' : value);
  }

  // ── Recent Scans ────────────────────────────────────────────────────────

  async function loadScans() {
    const body = byId('activity-scans-body');
    if (!body) return;

    try {
      // ⚠️ `/api/recent-scans` — the order is reversed from the obvious guess.
      // See the note in pages/dashboard.js: this path was wrong in the rebuilt
      // tree from the start and 404'd silently behind a bare catch.
      const data = await global.api.getJson(`/api/recent-scans?limit=${SCAN_LIMIT}`);
      const scans = data.scans || [];
      const payload = JSON.stringify(scans);
      if (payload === scansPayload) return;   // see the header note on re-rendering
      scansPayload = payload;

      setCount('activityScansCount', scans.length);
      global.ActivityFeed.renderScansInto(body, scans, 'No scan history yet.');
    } catch (error) {
      // Reported rather than left as a spinner: a permanent spinner reads as
      // "still loading" forever, and the user has no way to tell the difference.
      body.innerHTML =
        `<div class="p-3 text-center text-danger small">Could not load scan history: ${
          global.escapeHtml ? global.escapeHtml(error.message) : ''
        }</div>`;
    }
  }

  // ── Needs Review ────────────────────────────────────────────────────────

  async function loadApprovals() {
    const body = byId('activity-review-body');
    if (!body) return;

    try {
      const data = await global.api.getJson(
        `/api/metadata/pending-recommendations?limit=${REVIEW_LIMIT}`
      );
      const albums = data.albums || [];
      const payload = JSON.stringify(albums);
      if (payload === reviewPayload) return;
      reviewPayload = payload;

      setCount('activityReviewCount', albums.length);
      global.ActivityFeed.renderApprovalsInto(
        body, albums, 'Nothing needs review — the last scan left no changes to confirm.'
      );
    } catch (error) {
      body.innerHTML =
        `<div class="p-3 text-center text-danger small">Could not load recommendations: ${
          global.escapeHtml ? global.escapeHtml(error.message) : ''
        }</div>`;
    }
  }

  // ── Init ────────────────────────────────────────────────────────────────

  function refreshAll() {
    return Promise.all([loadScans(), loadApprovals()]);
  }

  document.addEventListener('DOMContentLoaded', function () {
    // Restore the tab BEFORE the first poll so a `#…Pane` link never flashes
    // the default tab first.
    activateTabFromHash();
    global.addEventListener('hashchange', activateTabFromHash);

    // Keep the URL in step with the visible tab (delegated — pill events fire on
    // the button, and the buttons are server-rendered).
    const tabs = byId('activityTabs');
    if (tabs) tabs.addEventListener('shown.bs.tab', rememberActiveTab);

    const recheck = byId('activityRecheckBtn');
    if (recheck) recheck.addEventListener('click', recheckPending);

    // The result box's Dismiss control is created by showRecheckResult, so it
    // is delegated to the box rather than bound to a button that did not exist.
    const resultBox = byId('activity-recheck-result');
    if (resultBox) {
      resultBox.addEventListener('click', function (event) {
        const button = event.target.closest('[data-action="dismiss-recheck"]');
        if (!button) return;
        resultBox.classList.add('d-none');
        resultBox.innerHTML = '';
      });
    }

    refreshAll();

    // ⚠️ A managed poller, not a bare setInterval: this module has no other
    // reason to hold a timer, and the poller stops on a hidden tab. The
    // dashboard's three uncleared setIntervals kept running in background tabs
    // for the life of the page — that is what ui/poller.js exists to prevent.
    if (!global.poller) return;
    poller = global.poller.create({
      interval: REFRESH_MS,
      immediate: false,
      onTick: refreshAll,
    });
    poller.start();
  });

  global.activityPage = {
    refreshAll,
    loadScans,
    loadApprovals,
    recheckPending,
    activateTabFromHash,
  };
})(window);

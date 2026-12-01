/* Extracted from config.js. Loads before config.js; owns this card's DOM. */
(function () {
  'use strict';

  function toast(title, message, type) {
    if (typeof window.showToast === 'function') {
      window.showToast(title, message, type);
    }
  }

  function esc(value) {
    return (window.escapeHtml || ((v) => String(v == null ? '' : v)))(value);
  }

  const starHistogramHtml = (...args) => (
    typeof window.starHistogramHtml === 'function'
      ? window.starHistogramHtml(...args)
      : ''
  );

  async function runStarResync(dryRun) {
    const out = document.getElementById('star_resync_output');
    const setOut = (html) => { if (out) out.innerHTML = html; };

    if (!dryRun && !confirm(
      'Re-rate every scored track from stored popularity data?\n\n' +
      'This rewrites star ratings in the database' +
      (document.getElementById('star_resync_write_file_tags')?.checked ? ', the music file tags' : '') +
      (document.getElementById('star_resync_sync_navidrome')?.checked ? ' and Navidrome' : '') +
      '.\n\nIt runs in the BACKGROUND — progress appears here and on the dashboard.\n\n' +
      'Run Preview first if you have not.'
    )) {
      return;
    }

    const btns = [
      document.getElementById('star_resync_preview_btn'),
      document.getElementById('star_resync_apply_btn')
    ].filter(Boolean);
    btns.forEach(b => { b.disabled = true; });
    setOut(dryRun ? 'Calculating preview…' : 'Starting re-rate…');

    try {
      // ⚠️ BOTH PREVIEW AND APPLY ARE BACKGROUND JOBS.
      //
      // A full-library preview does the same work as apply (it just writes
      // nothing), so it too outlives the reverse proxy's ~100s origin timeout.
      // The old inline preview then received the proxy's HTML page and
      // ``resp.json()`` threw ``Unexpected token '<'`` — the error reported
      // under these buttons. Both now POST to the fire-and-forget endpoint and
      // poll; the preview's per-track rows come back in the progress result.
      const resp = await fetch('/api/ratings/resync/apply', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ dry_run: !!dryRun })
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok || data.ok === false) {
        const detail = data.error || ('HTTP ' + resp.status);
        const hint = data.error ? '' : ' — the server returned a non-JSON page';
        setOut('<span class="text-' + (resp.status === 409 ? 'warning' : 'danger') + '">'
          + esc(detail + hint) + '</span>');
        btns.forEach(b => { b.disabled = false; });
        return;
      }
      setOut('<div class="alert alert-info py-2 mb-0">'
        + (dryRun
          ? 'Calculating preview in the background…'
          : 'Re-rate started in the background — it also appears on the dashboard.')
        + '</div>');
      pollStarResync(false, !!dryRun);
    } catch (err) {
      setOut('<span class="text-danger">' + esc(String(err)) + '</span>');
      btns.forEach(b => { b.disabled = false; });
    }
  }

  /**
   * Render a completed star-resync PREVIEW from its result envelope.
   * Used by the poller, so the table is never requested inline.
   */
  function renderStarPreview(data) {
    const changed = Array.isArray(data.changed_tracks) ? data.changed_tracks : [];
    const rows = changed.slice(0, 200).map(t => {
      const label = (t.artist ? t.artist + ' — ' : '') + (t.album || '');
      // WHY the tier moved. Without this the preview is a list of numbers and
      // the ten overlapping 5★ rules cannot be audited against real data.
      const reason = t.reason
        ? '<div class="small text-muted">' + esc(t.reason) + '</div>'
        : '';
      return '<tr><td>' + esc(t.title || '') + reason + '</td>'
        + '<td class="text-muted">' + esc(label) + '</td>'
        + '<td class="text-end">' + Number(t.lastfm_listeners || 0).toLocaleString() + '</td>'
        + '<td class="text-center text-nowrap">' + t.before + '★ → <strong>' + t.after + '★</strong></td></tr>';
    }).join('');

    return '<div class="alert alert-info py-2 mb-2">'
      + '<strong>Preview only — nothing was written.</strong> '
      + (data.albums || 0) + ' albums, ' + (data.tracks || 0) + ' tracks, '
      + '<strong>' + (data.changed || 0) + '</strong> rating(s) would change'
      + (data.seconds ? ' in ' + data.seconds + 's' : '') + '.'
      + (data.failed && data.failed.length
        ? ' <span class="text-danger">' + data.failed.length + ' album(s) failed.</span>'
        : '')
      + '</div>'
      + starHistogramHtml(data.star_histogram, data.five_star_albums)
      + (rows
        ? '<div style="max-height:24rem;overflow:auto"><table class="table table-sm table-striped mb-0">'
          + '<thead><tr><th>Track</th><th>Album</th><th class="text-end">Listeners</th><th class="text-center">Change</th></tr></thead>'
          + '<tbody>' + rows + '</tbody></table></div>'
          + (changed.length > 200
            ? '<div class="text-muted mt-1">Showing first 200 of ' + changed.length + '.</div>'
            : '')
        : '<div class="text-muted">No rating changes.</div>');
  }

  /**
   * Poll the background star-resync progress row until it stops running.
   *
   * ``silent`` is used for the page-load check: a run that finished BEFORE this
   * page was opened must not announce itself as though it just happened.
   */
  async function pollStarResync(silent, previewMode) {
    const out = document.getElementById('star_resync_output');
    const previewBtn = document.getElementById('star_resync_preview_btn');
    const applyBtn = document.getElementById('star_resync_apply_btn');

    try {
      const resp = await fetch('/api/ratings/resync/status', { cache: 'no-store' });
      const data = await resp.json().catch(() => null);
      // A poll that got a proxy/login HTML page is not a job failure.
      if (!data) return;
      if (!data || data.ok === false) return;

      const pct = Math.round(Number(data.percent_complete || 0));
      const phase = data.current_stage || '';
      const item = data.current_item || '';

      if (data.is_running) {
        if (applyBtn) applyBtn.disabled = true;
        if (out) {
          out.innerHTML = '<div class="alert alert-info py-2 mb-0">'
            + esc(phase) + (pct ? ' · ' + pct + '%' : '')
            + (item ? ' — ' + esc(item) : '')
            + '</div>';
        }
        setTimeout(function () { pollStarResync(false); }, 1500);
        return;
      }

      if (silent) return;  // a stale finished row: leave the card untouched

      if (previewBtn) previewBtn.disabled = false;
      if (applyBtn) applyBtn.disabled = false;
      const result = data.resync_result || null;
      if (data.status === 'failed') {
        if (out) {
          out.innerHTML = '<div class="alert alert-danger py-2 mb-0">'
            + esc(data.error || 'Resync failed — see the logs.') + '</div>';
        }
        return;
      }
      if (out && result) {
        // A preview's rows live in the progress result now, so render the same
        // table the old inline response produced.
        if (result.dry_run || previewMode) {
          out.innerHTML = renderStarPreview(result);
          return;
        }
        const vel = result.velocity || {};
        out.innerHTML = '<div class="alert alert-success py-2 mb-0">'
          + '<strong>Resync complete.</strong> '
          + (result.changed || 0) + ' rating(s) changed across '
          + (result.tracks || 0) + ' track(s) in ' + (result.albums || 0) + ' album(s)'
          + (result.seconds ? ' (' + result.seconds + 's)' : '') + '.'
          + (vel.enabled
            ? ' Velocity applied to ' + (vel.tracks || 0) + ' track(s), '
              + (vel.collisions || 0) + ' collision(s) damped.'
            : '')
          + '</div>';
      }
    } catch (_err) {
      // A failed poll is not a failed job — stop quietly.
    }
  }

document.addEventListener('DOMContentLoaded', function () {
    const resyncPreview = document.getElementById('star_resync_preview_btn');
    if (resyncPreview) resyncPreview.addEventListener('click', () => runStarResync(true));
    const resyncApply = document.getElementById('star_resync_apply_btn');
    if (resyncApply) resyncApply.addEventListener('click', () => runStarResync(false));
    // Resume polling for a job started from another tab / before a reload.
    if (resyncApply && document.getElementById('star_resync_output')) {
      pollStarResync(true);
    }
  });
})();

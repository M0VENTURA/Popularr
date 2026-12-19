(function (global) {
  'use strict';

  function esc(value) {
    return (global.escapeHtml || ((v) => String(v == null ? '' : v)))(value);
  }

  function renderItems(items) {
    const body = document.getElementById('coverRetryRows');
    if (!body) return;
    if (!items || !items.length) {
      body.innerHTML = '<tr><td colspan="5" class="text-center text-muted py-4">' +
        'No cover lookups waiting to retry.</td></tr>';
      return;
    }
    body.innerHTML = items.map((item) => {
      const artist = item.artist || '';
      const album = item.album || '';
      const title = item.title || item.scope_key || item.track_id || '—';
      return '<tr>' +
        '<td class="text-truncate" style="max-width: 16rem;" title="' + esc(title) + '">' + esc(title) + '</td>' +
        '<td class="small"><div class="text-truncate" style="max-width: 20rem;">' + esc(artist || '—') + '</div>' +
        '<div class="text-muted text-truncate" style="max-width: 20rem;">' + esc(album || '') + '</div></td>' +
        '<td>' + esc(String(item.attempt_count == null ? 0 : item.attempt_count)) + '</td>' +
        '<td class="small text-muted">' + esc(item.next_retry_at || '—') + '</td>' +
        '<td class="small text-muted text-truncate" style="max-width: 18rem;" title="' + esc(item.last_error || '') + '">' +
        esc(item.last_error || '—') + '</td>' +
        '</tr>';
    }).join('');
  }

  async function load() {
    const summary = document.getElementById('coverRetrySummary');
    try {
      const data = await global.api.getJson('/api/cover-retry-queue?limit=100');
      const backlog = Number(data.backlog) || 0;
      const incomplete = !!data.incomplete;
      if (summary) {
        summary.className = 'alert small ' + (backlog || incomplete ? 'alert-warning' : 'alert-success');
        summary.innerHTML = backlog || incomplete
          ? '<i class="bi bi-hourglass-split me-1"></i> ' +
            esc(String(backlog)) + ' lookup' + (backlog === 1 ? '' : 's') +
            ' awaiting retry' + (data.rescan_held ? ' — Navidrome rescan is paused until the queue is clean.' : '.')
          : '<i class="bi bi-check-circle me-1"></i> No pending cover retries.';
      }
      renderItems(data.items || []);
    } catch (error) {
      if (summary) {
        summary.className = 'alert alert-danger small';
        summary.textContent = 'Could not load cover retries: ' + error.message;
      }
    }
  }

  document.addEventListener('DOMContentLoaded', () => {
    const btn = document.getElementById('coverRetryRefreshBtn');
    if (btn) btn.addEventListener('click', load);
    load();
  });

  global.CoverRetries = { load };
})(window);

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

  /**
   * Render the library star distribution plus the albums carrying the 5★ top end.
   *
   * This is the fastest read on "did that change make the library too harsh or
   * too generous": the BEFORE and AFTER columns sit next to each other, so a
   * curve that shifted 40 tracks into 1★ is obvious without reading a single
   * per-track row.
   */
  function starHistogramHtml(histogram, fiveStarAlbums) {
    if (!histogram || !histogram.after) return '';
    const before = histogram.before || {};
    const after = histogram.after || {};
    const total = Number(histogram.total || 0);
    if (!total) return '';

    const rows = [5, 4, 3, 2, 1].map(function (n) {
      const b = Number(before[n] || 0);
      const a = Number(after[n] || 0);
      const pctBefore = total ? (b / total) * 100 : 0;
      const pctAfter = total ? (a / total) * 100 : 0;
      const delta = a - b;
      const deltaText = delta === 0
        ? '<span class="text-muted">—</span>'
        : '<span class="text-' + (delta > 0 ? 'success' : 'danger') + '">'
          + (delta > 0 ? '+' : '') + delta + '</span>';
      return '<tr>'
        + '<td class="text-nowrap">' + '★'.repeat(n) + '</td>'
        + '<td class="text-end">' + b + ' <span class="text-muted small">(' + pctBefore.toFixed(1) + '%)</span></td>'
        + '<td class="text-end">' + a + ' <span class="text-muted small">(' + pctAfter.toFixed(1) + '%)</span></td>'
        + '<td class="text-end">' + deltaText + '</td>'
        + '</tr>';
    }).join('');

    const albums = Array.isArray(fiveStarAlbums) ? fiveStarAlbums : [];
    const albumRows = albums.slice(0, 20).map(function (a) {
      return '<tr><td>' + esc(a.artist || '') + '</td><td>' + esc(a.album || '') + '</td>'
        + '<td class="text-center">' + Number(a.five_star_tracks || 0) + ' / '
        + Number(a.tracks || 0) + '</td></tr>';
    }).join('');

    return '<div class="row g-3 mb-3">'
      + '<div class="col-12 col-lg-5">'
      + '<div class="small fw-semibold mb-1">Library star distribution (' + total + ' rated tracks)</div>'
      + '<table class="table table-sm mb-0"><thead><tr>'
      + '<th>Rating</th><th class="text-end">Before</th><th class="text-end">After</th><th class="text-end">Δ</th>'
      + '</tr></thead><tbody>' + rows + '</tbody></table>'
      + '</div>'
      + '<div class="col-12 col-lg-7">'
      + '<div class="small fw-semibold mb-1">Albums by 5★ count (top 20)</div>'
      + (albumRows
        ? '<div style="max-height:12rem;overflow:auto"><table class="table table-sm mb-0"><thead><tr>'
          + '<th>Artist</th><th>Album</th><th class="text-center">5★</th></tr></thead><tbody>'
          + albumRows + '</tbody></table></div>'
        : '<div class="text-muted small">No 5★ tracks.</div>')
      + '</div>'
      + '</div>';
  }

  /* ── Collection popularity CSV (background) ─────────────────────────── */
  const POPULARITY_EXPORT_START = '/api/popularity/report/start';
  const POPULARITY_EXPORT_STATUS = '/api/popularity/report/status/';
  const POPULARITY_EXPORT_LATEST = '/api/popularity/report/latest';

  function renderPopularityExport(job) {
    const out = document.getElementById('popularity_export_output');
    if (!out || !job) return;
    if (job.status === 'done') {
      const kb = Number(job.bytes || 0) / 1024;
      out.innerHTML = '<span class="text-success"><i class="bi bi-check-circle"></i> '
        + 'Ready — ' + Number(job.rows || 0) + ' rows, '
        + (kb >= 1024 ? (kb / 1024).toFixed(1) + ' MB' : kb.toFixed(0) + ' KB')
        + '.</span> <a class="ms-1" href="' + esc(job.download_url || '#') + '">Download CSV</a>';
      return;
    }
    if (job.status === 'error') {
      out.innerHTML = '<span class="text-danger">Export failed: ' + esc(job.error || 'unknown error') + '</span>';
      return;
    }
    if (job.status === 'blocked') {
      out.innerHTML = '<span class="text-warning"><i class="bi bi-exclamation-triangle"></i> Export blocked — '
        + esc(job.error || 'another catalogue job is running. Retry when it finishes.') + '</span>';
      return;
    }
    if (job.status !== 'pending' && job.status !== 'running') {
      out.innerHTML = '<span class="text-muted">Export status: ' + esc(job.status || 'unknown') + '</span>';
      return;
    }
    // ⚠️ SAY WHICH PHASE IT IS IN. The job used to spend its whole life reading
    // "Building the CSV…" even while it was syncing playlists from Navidrome
    // (which is the slow part), so a long wait looked like a stuck CSV build.
    out.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>'
      + esc(job.phase || 'Building the CSV in the background…')
      + ' you can leave this page.';
  }

  async function runPopularityExport() {
    const btn = document.getElementById('popularity_export_start_btn');
    const out = document.getElementById('popularity_export_output');
    if (btn) btn.disabled = true;
    if (out) out.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>Starting…';

    try {
      const resp = await fetch(POPULARITY_EXPORT_START, { method: 'POST' });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok || data.success === false) {
        if (out) out.innerHTML = '<span class="text-danger">'
          + esc(data.error || ('HTTP ' + resp.status)) + '</span>';
        return;
      }
      renderPopularityExport(data.job);
      pollPopularityExport(data.job.id, 0);
    } catch (error) {
      if (out) out.innerHTML = '<span class="text-danger">' + esc(String(error)) + '</span>';
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function pollPopularityExport(jobId, failures) {
    const misses = Number(failures) || 0;
    try {
      const resp = await fetch(POPULARITY_EXPORT_STATUS + encodeURIComponent(jobId), { cache: 'no-store' });
      const data = await resp.json().catch(() => null);
      if (!resp.ok || !data || !data.job) {
        if (resp.status === 404 && misses >= 5) {
          const out = document.getElementById('popularity_export_output');
          if (out) out.innerHTML = '<span class="text-danger">Export job not found — try starting the export again.</span>';
          return;
        }
        // Do NOT stop polling on a transient worker/network miss: one failed
        // request used to leave the spinner turning forever.
        setTimeout(function () { pollPopularityExport(jobId, misses + 1); }, Math.min(10000, 1500 * (misses + 1)));
        return;
      }
      renderPopularityExport(data.job);
      if (data.job.status === 'pending' || data.job.status === 'running') {
        setTimeout(function () { pollPopularityExport(jobId, 0); }, 1500);
      }
    } catch (_error) {
      // A failed poll is not a failed export; retry with a capped backoff.
      setTimeout(function () { pollPopularityExport(jobId, misses + 1); }, Math.min(10000, 1500 * (misses + 1)));
    }
  }

  async function loadPopularityExportLatest() {
    if (!document.getElementById('popularity_export_output')) return;
    try {
      const resp = await fetch(POPULARITY_EXPORT_LATEST, { cache: 'no-store' });
      const data = await resp.json().catch(() => null);
      if (data && data.job && data.job.status === 'done') {
        renderPopularityExport(data.job);
      }
    } catch (_error) {
      // no ready report is a normal state
    }
  }

  /**
   * Preview or apply a star-rating resync.
   *
   * Re-rates from STORED popularity data — no Last.fm/ListenBrainz calls.
   * Preview writes nothing; Apply writes DB stars (plus file tags / Navidrome
   * per the toggles above). Deliberately does NOT auto-save the config first:
   * the run uses the SAVED config, so what runs matches what is stored.
   */

  /* ── Mixed-Rip Audit ──────────────────────────────────────────────────────
     Lists releases whose files disagree about identity-relevant tags. A folder
     that is one album to Navidrome (default PID: the MusicBrainz id wins) but
     several here is exactly the "saved the album but it is still split"
     report. Read-only. */
  async function runMixedRipAudit() {
    const out = document.getElementById('mixed_rip_audit_output');
    const btn = document.getElementById('mixed_rip_audit_btn');
    if (!out) return;
    if (btn) btn.disabled = true;
    out.innerHTML = '<span class="text-muted small">Scanning…</span>';

    try {
      const resp = await fetch('/api/popularity/mixed-rips', { cache: 'no-store' });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok || data.ok === false) {
        out.innerHTML = '<span class="text-danger small">'
          + esc(data.error || ('HTTP ' + resp.status)) + '</span>';
        return;
      }
      const rows = Array.isArray(data.mixed_rips) ? data.mixed_rips : [];
      if (!rows.length) {
        out.innerHTML = '<div class="alert alert-success py-2 mb-0 small">'
          + 'No mixed rips found — every MusicBrainz release has consistent tags.</div>';
        return;
      }

      const body = rows.map(function (r) {
        const conflicts = Object.keys(r.conflicts || {}).map(function (k) {
          const values = (r.conflicts[k] || []).map(function (v) {
            return v === '' ? '<em>(blank)</em>' : esc(v);
          }).join(' | ');
          return '<div class="small"><span class="text-muted">' + esc(k) + ':</span> '
            + values + '</div>';
        }).join('');
        return '<tr><td>' + esc(r.artist || '') + '</td>'
          + '<td class="small">' + (r.albums || []).map(esc).join('<br>') + '</td>'
          + '<td class="text-center">' + Number(r.tracks || 0) + '</td>'
          + '<td>' + conflicts + '</td></tr>';
      }).join('');

      out.innerHTML = '<div class="alert alert-warning py-2 mb-2 small">'
        + '<strong>' + rows.length + '</strong> release(s) carry conflicting tags. '
        + 'Retag the whole folder in one Picard pass (Clear existing tags), then run a '
        + '<strong>full</strong> Navidrome scan — quick scans do not re-derive album IDs.'
        + '</div>'
        + '<div style="max-height:26rem;overflow:auto"><table class="table table-sm table-striped mb-0">'
        + '<thead><tr><th>Artist</th><th>Album titles</th><th class="text-center">Tracks</th>'
        + '<th>Conflicting tags</th></tr></thead><tbody>' + body + '</tbody></table></div>';
    } catch (err) {
      out.innerHTML = '<span class="text-danger small">' + esc(String(err)) + '</span>';
    } finally {
      if (btn) btn.disabled = false;
    }
  }

document.addEventListener('DOMContentLoaded', function () {
    const btn = document.getElementById('popularity_export_start_btn');
    if (btn) {
      btn.addEventListener('click', runPopularityExport);
      loadPopularityExportLatest();
    }
    const mixed = document.getElementById('mixed_rip_audit_btn');
    if (mixed) mixed.addEventListener('click', runMixedRipAudit);
  });

  window.starHistogramHtml = starHistogramHtml;
})();

/* Rating Engine V2 card: preview, apply, poll and report download. */
(function () {
  'use strict';

  function esc(value) {
    return (window.escapeHtml || ((v) => String(v == null ? '' : v)))(value);
  }

  function pct(value) {
    const n = Number(value);
    return Number.isFinite(n) ? (n * 100).toFixed(1) + '%' : '—';
  }

  function renderResult(data) {
    const rows = (Array.isArray(data.changed_tracks) ? data.changed_tracks : [])
      .slice(0, 200).map((t) => {
        return '<tr><td>' + esc(t.title || '')
          + (t.reason ? '<div class="small text-muted">' + esc(t.reason) + '</div>' : '')
          + '</td><td>' + esc((t.artist || '') + (t.album ? ' — ' + t.album : '')) + '</td>'
          + '<td class="text-end">' + pct(t.catalogue_percentile) + '</td>'
          + '<td class="text-end">' + pct(t.album_percentile) + '</td>'
          + '<td>' + esc(t.album_tier || '—') + '</td>'
          + '<td class="text-center text-nowrap">' + (t.before || 0) + '★ → <strong>' + (t.after || 0) + '★</strong></td>'
          + '</tr>';
      }).join('');

    const hist = data.star_histogram || {};
    const before = hist.before || {};
    const after = hist.after || {};
    const histHtml = [1, 2, 3, 4, 5].map((n) =>
      '<span class="me-3">' + n + '★ ' + (before[n] || 0) + ' → <strong>' + (after[n] || 0) + '</strong></span>'
    ).join('');

    const held = Number(data.confidence_held || 0);
    return '<div class="alert alert-info py-2 mb-2"><strong>'
      + (data.apply ? 'V2 applied.' : 'V2 preview — nothing was written; this is what Apply would change.')
      + '</strong> ' + (data.albums || 0) + ' albums, ' + (data.tracks || 0)
      + ' tracks, <strong>' + (data.changed || 0) + '</strong>'
      + (data.apply ? ' changed.' : ' would change.')
      + (held ? ' <span class="ms-2">' + held + ' proposed change(s) held by the confidence gate.</span>' : '')
      + '</div>'
      + '<div class="small mb-2">' + histHtml + '</div>'
      + (rows
        ? '<div style="max-height:26rem;overflow:auto"><table class="table table-sm table-striped mb-0">'
          + '<thead><tr><th>Track</th><th>Artist / Album</th><th class="text-end">Catalogue</th>'
          + '<th class="text-end">Album</th><th>Tier</th><th class="text-center">Change</th></tr></thead>'
          + '<tbody>' + rows + '</tbody></table></div>'
        : '<div class="text-muted">No rating changes.</div>');
  }

  async function run(preview) {
    const out = document.getElementById('rating_v2_output');
    const previewBtn = document.getElementById('rating_v2_preview_btn');
    const applyBtn = document.getElementById('rating_v2_apply_btn');
    if (!preview && !confirm(
      'Apply Rating Engine V2 to every track?\n\n'
      + 'This rewrites star ratings and, if enabled in Star Rating Resync, '
      + 'the music file tags and Navidrome ratings.\n\n'
      + 'Run Preview first if you have not.'
    )) return;

    [previewBtn, applyBtn].forEach((b) => { if (b) b.disabled = true; });
    if (out) out.textContent = preview ? 'Starting V2 preview…' : 'Starting V2 apply…';
    try {
      const resp = await fetch(preview ? '/api/ratings/v2/preview' : '/api/ratings/v2/apply', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({})
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok || data.ok === false) {
        if (out) out.innerHTML = '<span class="text-danger">' + esc(data.error || ('HTTP ' + resp.status)) + '</span>';
        [previewBtn, applyBtn].forEach((b) => { if (b) b.disabled = false; });
        return;
      }
      if (out) out.innerHTML = '<div class="alert alert-info py-2 mb-0">'
        + (preview ? 'V2 preview running in the background…' : 'V2 apply running in the background…')
        + '</div>';
      poll(preview);
    } catch (err) {
      if (out) out.innerHTML = '<span class="text-danger">' + esc(String(err)) + '</span>';
      [previewBtn, applyBtn].forEach((b) => { if (b) b.disabled = false; });
    }
  }

  async function poll(preview) {
    const out = document.getElementById('rating_v2_output');
    const previewBtn = document.getElementById('rating_v2_preview_btn');
    const applyBtn = document.getElementById('rating_v2_apply_btn');
    try {
      const url = preview ? '/api/ratings/v2/preview/status' : '/api/ratings/v2/apply/status';
      const resp = await fetch(url, { cache: 'no-store' });
      const data = await resp.json().catch(() => null);
      if (!data || data.ok === false) return;
      if (data.is_running) {
        if (previewBtn) previewBtn.disabled = true;
        if (applyBtn) applyBtn.disabled = true;
        // ⭐ SHOW THE PERCENT AND THE ITEM COUNT, not just the stage sentence.
        // A full-library write ran for minutes behind one unchanging line, which
        // reads as hung. processed_items/total_items are populated from the
        // batched writes now; percent_complete carries the stage progress.
        const pct = Math.max(0, Math.min(100, Number(data.percent_complete || 0)));
        const done = data.processed_items;
        const total = data.total_items;
        const count = (done != null && total)
          ? ' · ' + Number(done).toLocaleString() + '/' + Number(total).toLocaleString()
          : '';
        if (out) out.innerHTML = '<div class="alert alert-info py-2 mb-0">'
          + '<div class="d-flex justify-content-between gap-2">'
          + '<span>' + esc(data.current_stage || 'Rating V2')
          + (data.current_item ? ' — ' + esc(data.current_item) : '') + '</span>'
          + '<span class="text-nowrap">' + pct + '%' + count + '</span></div>'
          + '<div class="progress mt-2" role="progressbar" aria-valuenow="' + pct
          + '" aria-valuemin="0" aria-valuemax="100" style="height:6px;">'
          + '<div class="progress-bar" style="width:' + pct + '%"></div></div>'
          + '</div>';
        setTimeout(() => poll(preview), 1500);
        return;
      }
      if (previewBtn) previewBtn.disabled = false;
      if (applyBtn) applyBtn.disabled = false;
      if (data.status === 'failed') {
        if (out) out.innerHTML = '<div class="alert alert-danger py-2 mb-0">'
          + esc(data.error || 'Rating V2 failed — see the logs.') + '</div>';
        return;
      }
      if (out && data.resync_result) out.innerHTML = renderResult(data.resync_result);
    } catch (_err) {
      // Poll failures are not job failures.
    }
  }

  function syncRatingEngineSections() {
    // V2 is the only rating engine. The V1-only cards are gone; keep the
    // class hooks so an old cached template cannot hide the V2 controls.
    document.querySelectorAll('.rating-v1-only').forEach((el) => {
      el.classList.add('d-none');
    });
    document.querySelectorAll('.rating-v2-only').forEach((el) => {
      el.classList.remove('d-none');
    });
    const v1Note = document.getElementById('ratingV1HiddenNote');
    if (v1Note) v1Note.classList.add('d-none');
    const v2Note = document.getElementById('ratingV2DisabledNote');
    if (v2Note) v2Note.classList.add('d-none');
  }

  async function runPhase5DryRun() {
    const out = document.getElementById('phase5_dry_run_output');
    const btn = document.getElementById('phase5_dry_run_btn');
    if (btn) btn.disabled = true;
    if (out) out.textContent = 'Starting Phase 5 dry run…';
    try {
      const resp = await fetch('/api/phase5/dry-run', { method: 'POST' });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok && resp.status !== 409) {
        throw new Error(data.error || ('HTTP ' + resp.status));
      }
      pollPhase5DryRun();
    } catch (err) {
      if (out) out.innerHTML = '<span class="text-danger">' + esc(String(err)) + '</span>';
      if (btn) btn.disabled = false;
    }
  }

  async function pollPhase5DryRun() {
    const out = document.getElementById('phase5_dry_run_output');
    const btn = document.getElementById('phase5_dry_run_btn');
    const link = document.getElementById('phase5_dry_run_report_link');
    try {
      const resp = await fetch('/api/phase5/dry-run/status', { cache: 'no-store' });
      const data = await resp.json().catch(() => null);
      if (!data) return;
      const lockResp = await fetch('/api/catalogue/lock/status', { cache: 'no-store' }).catch(() => null);
      const lock = lockResp ? await lockResp.json().catch(() => null) : null;
      if (lock && lock.held && out) {
        out.innerHTML = '<div class="small text-warning mb-1">Catalogue lock held by '
          + esc(lock.job || 'job') + ' (pid ' + esc(lock.pid || '') + ') since '
          + esc(lock.held_since || '') + '</div>';
      }
      if (data.status === 'running') {
        if (out) out.innerHTML = '<div class="alert alert-info py-2 mb-0">Phase 5 dry run running…</div>';
        setTimeout(pollPhase5DryRun, 2000);
        return;
      }
      if (btn) btn.disabled = false;
      if (link) link.classList.toggle('d-none', data.status !== 'done');
      if (data.status === 'done' && out) {
        out.innerHTML = '<div class="alert alert-success py-2 mb-0">Dry run '
          + esc(data.result || 'COMPLETE') + ' — '
          + esc(data.tracks || 0) + ' tracks, '
          + esc(data.material_deltas || 0) + ' material delta(s). '
          + (data.lock_warning ? '<div class="small text-warning">' + esc(data.lock_warning) + '</div>' : '')
          + '<a href="/api/phase5/dry-run/report">JSON</a> · '
          + '<a href="/api/phase5/dry-run/report.csv">CSV</a></div>';
      } else if (data.status === 'failed' && out) {
        out.innerHTML = '<div class="alert alert-danger py-2 mb-0">'
          + esc(data.error || 'Phase 5 dry run failed') + '</div>';
      }
    } catch (_err) { /* poll failure is not job failure */ }
  }

  async function refreshLockButton() {
    // ⭐ ONLY WHEN THE HOLDER IS ACTUALLY DEAD.
    //
    // The button used to be always visible, so it invited clearing a lock that
    // a live import/apply was holding. The API reports `stale_pid` ONLY after it
    // has confirmed the holder process is gone, so its presence is the signal.
    const btn = document.getElementById('phase5_clear_lock_btn');
    if (!btn) return;
    try {
      const resp = await fetch('/api/catalogue/lock/status', { cache: 'no-store' });
      const lock = await resp.json().catch(() => null);
      const stale = Boolean(lock && (lock.stale_pid || lock.stale_job));
      btn.classList.toggle('d-none', !stale);
    } catch (_err) {
      btn.classList.add('d-none');
    }
  }

  async function clearCatalogueLock() {
    const out = document.getElementById('phase5_dry_run_output');
    const confirmed = window.ui && window.ui.confirm
      ? await window.ui.confirm({
          title: 'Clear the stale catalogue lock?',
          message: 'The process holding it is no longer running.',
          detail: 'Only do this if no import, rating apply or genre apply is running. Starting a job while another is still writing can corrupt the catalogue.',
        })
      : window.confirm('Clear the stale catalogue lock? Only if no catalogue job is running.');
    if (!confirmed) return;
    try {
      const resp = await fetch('/api/catalogue/lock/release?force=1', { method: 'POST' });
      const data = await resp.json().catch(() => ({}));
      if (out) out.innerHTML = '<div class="alert alert-info py-2 mb-0">'
        + esc(data.released ? 'Stale lock metadata cleared.' : (data.reason || 'Lock is still live.'))
        + '</div>';
      refreshLockButton();
    } catch (err) {
      if (out) out.innerHTML = '<span class="text-danger">' + esc(String(err)) + '</span>';
    }
  }

  document.addEventListener('DOMContentLoaded', function () {
    syncRatingEngineSections();
    const previewBtn = document.getElementById('rating_v2_preview_btn');
    const applyBtn = document.getElementById('rating_v2_apply_btn');
    const phase5Btn = document.getElementById('phase5_dry_run_btn');
    const clearLockBtn = document.getElementById('phase5_clear_lock_btn');
    if (previewBtn) previewBtn.addEventListener('click', () => run(true));
    if (applyBtn) applyBtn.addEventListener('click', () => run(false));
    if (phase5Btn) phase5Btn.addEventListener('click', runPhase5DryRun);
    if (clearLockBtn) clearLockBtn.addEventListener('click', clearCatalogueLock);
    if (previewBtn && document.getElementById('rating_v2_output')) poll(true);
    if (phase5Btn) pollPhase5DryRun();
    refreshLockButton();
  });
})();

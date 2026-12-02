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

    return '<div class="alert alert-info py-2 mb-2"><strong>'
      + (data.apply ? 'V2 applied.' : 'V2 preview only — stars and files were not changed.')
      + '</strong> ' + (data.albums || 0) + ' albums, ' + (data.tracks || 0)
      + ' tracks, <strong>' + (data.changed || 0) + '</strong> changed.</div>'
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
        if (out) out.innerHTML = '<div class="alert alert-info py-2 mb-0">'
          + esc(data.current_stage || 'Rating V2')
          + (data.current_item ? ' — ' + esc(data.current_item) : '') + '</div>';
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
    const toggle = document.getElementById('rating_v2_enabled');
    const enabled = !!(toggle && toggle.checked);
    document.querySelectorAll('.rating-v1-only').forEach((el) => {
      el.classList.toggle('d-none', enabled);
    });
    document.querySelectorAll('.rating-v2-only').forEach((el) => {
      el.classList.toggle('d-none', !enabled);
    });
    const v1Note = document.getElementById('ratingV1HiddenNote');
    if (v1Note) v1Note.classList.toggle('d-none', !enabled);
    const v2Note = document.getElementById('ratingV2DisabledNote');
    if (v2Note) v2Note.classList.toggle('d-none', enabled);
  }

  document.addEventListener('DOMContentLoaded', function () {
    const toggle = document.getElementById('rating_v2_enabled');
    if (toggle) toggle.addEventListener('change', syncRatingEngineSections);
    syncRatingEngineSections();
    const previewBtn = document.getElementById('rating_v2_preview_btn');
    const applyBtn = document.getElementById('rating_v2_apply_btn');
    if (previewBtn) previewBtn.addEventListener('click', () => run(true));
    if (applyBtn) applyBtn.addEventListener('click', () => run(false));
    if (previewBtn && document.getElementById('rating_v2_output')) poll(true);
  });
})();

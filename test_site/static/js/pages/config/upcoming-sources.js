/* ==========================================================================
   Config page → Upcoming Releases Sources.

   Extracted verbatim from config.js. The list is edited inside this module and
   handed to the config collector through window.getUpcomingSourcesForSave(),
   so config.js no longer owns the source editor.
   ========================================================================== */

(function () {
  'use strict';

  let upcomingSources = [];

  // Valid Wikipedia column types (order matters: position in the table).
  const UPCOMING_COLUMN_TYPES = ['day', 'artist', 'album', 'genre'];

  function esc(value) {
    return (window.escapeHtml || ((v) => String(v == null ? '' : v)))(value);
  }

  function toast(title, message, type) {
    if (typeof window.showToast === 'function') {
      window.showToast(title, message, type);
    }
  }

  function buildColumnSelects(prefix, values) {
    const current = Array.isArray(values) && values.length ? values : ['day', 'artist', 'album'];
    let html = '<div class="row g-2">';
    for (let i = 0; i < 4; i++) {
      const pos = current[i] || '';
      html += `<div class="col-6 col-md-3"><select class="form-select form-select-sm" id="${prefix}col${i}">`;
      html += `<option value="">—</option>`;
      UPCOMING_COLUMN_TYPES.forEach((t) => {
        html += `<option value="${t}"${t === pos ? ' selected' : ''}>${t}</option>`;
      });
      html += '</select></div>';
    }
    html += '</div>';
    return html;
  }

  function readColumnSelects(prefix) {
    const cols = [];
    for (let i = 0; i < 4; i++) {
      const el = document.getElementById(prefix + 'col' + i);
      if (el && el.value) cols.push(el.value);
    }
    return cols;
  }

  function validateSourceKey(key, existingKeys) {
    if (!key) return 'Source key is required';
    if (!/^[a-zA-Z0-9_-]+$/.test(key)) return 'Source key may only contain letters, numbers, underscores and dashes';
    if (!/(19|20)\d{2}/.test(key)) return 'Source key must include a 4-digit year (e.g. 2026_jazz) for date parsing';
    if (existingKeys && existingKeys.includes(key)) return `Source key "${key}" already exists`;
    return null;
  }

  function initUpcomingSourcesUI() {
    const config = window.pageConfig || {};
    const savedSources = ((config.upcoming_releases || {}).sources || []);
    if (Array.isArray(savedSources) && savedSources.length > 0) {
      upcomingSources = savedSources.map((s) => Object.assign({}, s));
    } else {
      const y = new Date().getFullYear();
      upcomingSources = [
        { key: `${y}_albums`,      name: `General ${y} Albums`,        url: `https://en.wikipedia.org/wiki/List_of_${y}_albums`,            columns: ['day','artist','album','genre'], enabled: true },
        { key: `${y}_heavy_metal`, name: `Heavy Metal ${y}`,           url: `https://en.wikipedia.org/wiki/${y}_in_heavy_metal_music`,      columns: ['day','artist','album'],         enabled: true },
        { key: `${y}_rock`,        name: `Rock Music ${y}`,            url: `https://en.wikipedia.org/wiki/${y}_in_rock_music`,             columns: ['day','artist','album'],         enabled: true },
        { key: `${y}_kpop`,        name: `K-Pop/Korean Music ${y}`,    url: `https://en.wikipedia.org/wiki/${y}_in_South_Korean_music`,     columns: ['day','album','artist'],         enabled: true },
        { key: `${y}_american`,    name: `American Music ${y}`,        url: `https://en.wikipedia.org/wiki/${y}_in_American_music`,         columns: ['day','album','artist'],         enabled: true },
      ];
    }
    renderUpcomingSourcesList();
  }

  function renderUpcomingSourcesList() {
    const container = document.getElementById('upcomingSourcesList');
    if (!container) return;
    if (upcomingSources.length === 0) {
      container.innerHTML = '<p class="text-muted fst-italic">No sources configured. Add a source below.</p>';
      return;
    }
    container.innerHTML = upcomingSources.map((src, idx) => buildUpcomingSourceRow(src, idx)).join('');
  }

  function buildUpcomingSourceRow(src, idx) {
    const enabled = src.enabled !== false;
    const cols = Array.isArray(src.columns) ? src.columns : ['day','artist','album'];
    const colBadges = cols.map((c) => {
      if (c === 'genre') {
        return `<span class="badge bg-secondary" title="Skipped during parsing" style="text-decoration:line-through;">${esc(c)}</span>`;
      }
      return `<span class="badge bg-primary">${esc(c)}</span>`;
    }).join(' <i class="bi bi-arrow-right-short text-muted"></i> ');
    return `<div class="border rounded p-3 mb-2" id="srcRow_${idx}" style="background: var(--secondary-bg, #1e1e1e);">
      <div class="d-flex flex-column flex-md-row align-items-md-start gap-3">
        <div class="form-check form-switch pt-1 flex-shrink-0">
          <input class="form-check-input" type="checkbox" role="switch" id="srcEnabled_${idx}"
                 ${enabled ? 'checked' : ''} onchange="toggleUpcomingSourceEnabled(${idx})">
        </div>
        <div class="flex-grow-1 overflow-hidden">
          <div class="d-flex flex-wrap align-items-center gap-2 mb-1">
            <strong>${esc(src.name)}</strong>
            <code class="text-muted small">${esc(src.key)}</code>
            ${!enabled ? '<span class="badge bg-secondary">Disabled</span>' : ''}
          </div>
          <div class="text-muted small mb-2 text-truncate">
            <i class="bi bi-link-45deg"></i>
            <a href="${esc(src.url)}" target="_blank" rel="noopener noreferrer" class="text-muted">${esc(src.url)}</a>
          </div>
          <div class="d-flex flex-wrap align-items-center gap-1">
            <small class="text-muted me-1">Column order:</small>
            ${colBadges}
          </div>
        </div>
        <div class="d-flex gap-2 flex-shrink-0">
          <button type="button" class="btn btn-outline-secondary btn-sm" onclick="editUpcomingSource(${idx})" title="Edit source">
            <i class="bi bi-pencil"></i>
          </button>
          <button type="button" class="btn btn-outline-danger btn-sm" onclick="removeUpcomingSource(${idx})" title="Remove source">
            <i class="bi bi-trash"></i>
          </button>
        </div>
      </div>
    </div>`;
  }

  function toggleUpcomingSourceEnabled(idx) {
    const cb = document.getElementById('srcEnabled_' + idx);
    if (cb && upcomingSources[idx]) upcomingSources[idx].enabled = cb.checked;
  }

  function editUpcomingSource(idx) {
    const src = upcomingSources[idx];
    if (!src) return;
    const row = document.getElementById('srcRow_' + idx);
    if (!row) return;
    const cols = Array.isArray(src.columns) ? src.columns : ['day', 'artist', 'album'];
    row.innerHTML = `<div class="row g-2 mb-2">
      <div class="col-12 col-md-4">
        <label class="form-label small fw-bold">Source Key</label>
        <input type="text" class="form-control form-control-sm" id="editSrcKey_${idx}" value="${esc(src.key)}" placeholder="e.g. 2026_jazz">
        <div class="form-text">Must include a 4-digit year</div>
      </div>
      <div class="col-12 col-md-4">
        <label class="form-label small fw-bold">Display Name</label>
        <input type="text" class="form-control form-control-sm" id="editSrcName_${idx}" value="${esc(src.name)}">
      </div>
      <div class="col-12 col-md-4">
        <label class="form-label small fw-bold">Column Order</label>
        ${buildColumnSelects('editSrcCols_' + idx + '_', cols)}
      </div>
      <div class="col-12">
        <label class="form-label small fw-bold">Wikipedia URL</label>
        <input type="url" class="form-control form-control-sm" id="editSrcUrl_${idx}" value="${esc(src.url)}">
      </div>
    </div>
    <div class="d-flex gap-2">
      <button type="button" class="btn btn-primary btn-sm" onclick="saveUpcomingSourceEdit(${idx})">
        <i class="bi bi-check-circle"></i> Save
      </button>
      <button type="button" class="btn btn-outline-secondary btn-sm" onclick="renderUpcomingSourcesList()">Cancel</button>
    </div>`;
  }

  function saveUpcomingSourceEdit(idx) {
    const key  = (document.getElementById('editSrcKey_' + idx)?.value  || '').trim();
    const name = (document.getElementById('editSrcName_' + idx)?.value || '').trim();
    const url  = (document.getElementById('editSrcUrl_' + idx)?.value  || '').trim();
    if (!key || !name || !url) { toast('Error', 'Key, name, and URL are required', 'warning'); return; }
    const keyErr = validateSourceKey(key, upcomingSources.map((s) => s.key).filter((_, i) => i !== idx));
    if (keyErr) { toast('Error', keyErr, 'warning'); return; }
    const cols = readColumnSelects('editSrcCols_' + idx + '_');
    if (!cols.includes('artist') || !cols.includes('album')) {
      toast('Error', 'Column order must include both "artist" and "album"', 'warning'); return;
    }
    upcomingSources[idx] = { ...upcomingSources[idx], key, name, url, columns: cols };
    renderUpcomingSourcesList();
  }

  function removeUpcomingSource(idx) {
    const src = upcomingSources[idx];
    if (!src) return;
    if (!confirm('Remove source "' + src.name + '"?')) return;
    upcomingSources.splice(idx, 1);
    renderUpcomingSourcesList();
  }

  function toggleAddUpcomingSourceForm() {
    const form = document.getElementById('addUpcomingSourceForm');
    if (!form) return;
    const willShow = form.classList.contains('d-none');
    form.classList.toggle('d-none');
    if (willShow) {
      const container = document.getElementById('newSrcColumns');
      if (container) container.innerHTML = buildColumnSelects('newSrcCol', ['day', 'artist', 'album']);
    }
  }

  function addUpcomingSource() {
    const key     = (document.getElementById('newSrcKey')?.value     || '').trim();
    const name    = (document.getElementById('newSrcName')?.value    || '').trim();
    const url     = (document.getElementById('newSrcUrl')?.value     || '').trim();
    if (!key || !name || !url) { toast('Error', 'Key, name, and URL are required', 'warning'); return; }
    const keyErr = validateSourceKey(key, upcomingSources.map((s) => s.key));
    if (keyErr) { toast('Error', keyErr, 'warning'); return; }
    const cols = readColumnSelects('newSrcCol');
    if (!cols.includes('artist') || !cols.includes('album')) {
      toast('Error', 'Column order must include both "artist" and "album"', 'warning'); return;
    }
    upcomingSources.push({ key, name, url, columns: cols, enabled: true });
    document.getElementById('newSrcKey').value = '';
    document.getElementById('newSrcName').value = '';
    document.getElementById('newSrcUrl').value = '';
    const container = document.getElementById('newSrcColumns');
    if (container) container.innerHTML = buildColumnSelects('newSrcCol', ['day', 'artist', 'album']);
    toggleAddUpcomingSourceForm();
    renderUpcomingSourcesList();
  }

  function getUpcomingSourcesForSave() {
    upcomingSources.forEach((src, idx) => {
      const cb = document.getElementById('srcEnabled_' + idx);
      if (cb) src.enabled = cb.checked;
    });
    return upcomingSources.map((s) => ({
      key: s.key,
      name: s.name,
      url: s.url,
      columns: Array.isArray(s.columns) ? s.columns : ['day','artist','album'],
      enabled: s.enabled !== false,
    }));
  }

  document.addEventListener('DOMContentLoaded', function () {
    if (document.getElementById('upcomingSourcesList')) {
      initUpcomingSourcesUI();
    }
  });

  window.getUpcomingSourcesForSave = getUpcomingSourcesForSave;
  window.toggleUpcomingSourceEnabled = toggleUpcomingSourceEnabled;
  window.editUpcomingSource = editUpcomingSource;
  window.saveUpcomingSourceEdit = saveUpcomingSourceEdit;
  window.removeUpcomingSource = removeUpcomingSource;
  window.toggleAddUpcomingSourceForm = toggleAddUpcomingSourceForm;
  window.addUpcomingSource = addUpcomingSource;
  window.renderUpcomingSourcesList = renderUpcomingSourcesList;
})();

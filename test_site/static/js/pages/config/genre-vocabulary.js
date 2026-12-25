/* ==========================================================================
   Config page → Genre Vocabulary editor.

   Extracted from config.js. The vocabulary is a JSON data file with its own
   endpoints, so this card needs nothing from the config collector. It binds
   its own buttons and the table/JSON view switch.
   ========================================================================== */

(function () {
  'use strict';

  function toast(title, message, type) {
    if (typeof window.showToast === 'function') {
      window.showToast(title, message, type);
    }
  }

  // The vocabulary is a JSON DATA FILE in the config volume, not part of
  // config.yaml, so it has its own load/save/validate/reset endpoints. A save
  // is refused by the server when the JSON is invalid — a broken vocabulary
  // would silently produce no genres at all during a scan.
  function setGenreVocabStatus(message, kind) {
    const el = document.getElementById('genre_vocab_status');
    if (!el) return;
    el.textContent = message || '';
    el.className = kind === 'error' ? 'text-danger'
      : kind === 'success' ? 'text-success'
      : 'text-muted';
  }

  function renderGenreVocabProblems(data) {
    const box = document.getElementById('genre_vocab_problems');
    if (!box) return;
    const problems = (data && data.problems) || [];
    if (!problems.length) {
      box.innerHTML = '';
      return;
    }
    const items = problems.map(p => `<li>${String(p).replace(/</g, '&lt;')}</li>`).join('');
    const more = (data.problem_count || problems.length) > problems.length
      ? `<div class="small text-muted">…and ${data.problem_count - problems.length} more</div>`
      : '';
    box.innerHTML = `<div class="alert alert-danger py-2 mb-0"><strong>Not saved — the vocabulary is invalid:</strong>`
      + `<ul class="mb-0 ps-3 mt-1 small">${items}</ul>${more}</div>`;
  }

  function loadGenreVocabulary() {
    setGenreVocabStatus('Loading…');
    renderGenreVocabProblems({ problems: [] });
    fetch('/api/maintenance/genre-vocabulary')
      .then(r => {
        const ct = r.headers.get('content-type') || '';
        if (!ct.includes('application/json')) throw new Error('Server returned non-JSON response');
        return r.json();
      })
      .then(data => {
        if (data.error) throw new Error(data.error);
        const text = document.getElementById('genre_vocab_text');
        if (text) text.value = data.text || '';
        const source = document.getElementById('genre_vocab_source');
        if (source) {
          let line = `${data.genres} genres, ${data.moods} moods, ${data.countries} countries, `
            + `${data.regions} regions — from ${data.is_override ? 'your edited copy' : 'the shipped default'} (${data.source_path})`;
          if (data.base_version || data.shipped_version) {
            line += ` · base v${data.base_version ?? '?'}, shipped v${data.shipped_version ?? '?'}`;
          }
          if (data.notice) line += ` · ${data.notice}`;
          if (Array.isArray(data.conflicts) && data.conflicts.length) {
            line += ` · conflicts: ${data.conflicts.slice(0, 3).join('; ')}`;
            if (data.conflicts.length > 3) line += ` (+${data.conflicts.length - 3} more)`;
          }
          source.textContent = line;
        }
        setGenreVocabStatus('Loaded', 'success');
        renderGenreVocabularyTable();
      })
      .catch(e => setGenreVocabStatus('Load failed: ' + e.message, 'error'));
  }

  function validateGenreVocabulary() {
    const text = (document.getElementById('genre_vocab_text') || {}).value || '';
    let parsed;
    try {
      parsed = JSON.parse(text);
    } catch (e) {
      renderGenreVocabProblems({ problems: ['invalid JSON: ' + e.message], problem_count: 1 });
      setGenreVocabStatus('Invalid JSON', 'error');
      return;
    }
    const genres = Array.isArray(parsed.genres) ? parsed.genres : [];
    const ids = new Set();
    const problems = [];
    if (!genres.length) problems.push("'genres' must be a non-empty list");
    genres.forEach((g, i) => {
      if (!g || typeof g !== 'object') { problems.push(`genres[${i}] is not an object`); return; }
      if (!g.id) problems.push(`genres[${i}] has no id`);
      else if (ids.has(g.id)) problems.push(`duplicate id '${g.id}'`);
      else ids.add(g.id);
      if (!g.display) problems.push(`genre '${g.id || i}' has no display`);
    });
    // Parent references need a second pass — a parent may be defined later.
    genres.forEach(g => {
      if (g && g.parent && !ids.has(g.parent)) {
        problems.push(`genre '${g.id}' has parent '${g.parent}', which is not a genre id`);
      }
    });

    if (problems.length) {
      renderGenreVocabProblems({ problems, problem_count: problems.length });
      setGenreVocabStatus(`${problems.length} problem(s)`, 'error');
    } else {
      renderGenreVocabProblems({ problems: [] });
      setGenreVocabStatus(`${genres.length} genres — looks valid`, 'success');
    }
  }

  function saveGenreVocabulary() {
    const text = (document.getElementById('genre_vocab_text') || {}).value || '';
    const btn = document.getElementById('genre_vocab_save');
    const original = btn ? btn.innerHTML : '';
    if (btn) {
      btn.disabled = true;
      btn.innerHTML = '<span class="spinner-border spinner-border-sm me-2"></span>Saving…';
    }
    fetch('/api/maintenance/genre-vocabulary', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text: text })
    })
    .then(r => r.json().then(body => ({ ok: r.ok, body })))
    .then(({ ok, body }) => {
      if (body.error) throw new Error(body.error);
      renderGenreVocabProblems(body);
      if (ok && body.success) {
        setGenreVocabStatus(`Saved — ${body.genres} genres, ${body.moods} moods`, 'success');
        toast('Genre Vocabulary', `Saved ${body.genres} genres and ${body.moods} moods.`, 'success');
        loadGenreVocabulary();
        if (Array.isArray(body.conflicts) && body.conflicts.length) {
          setGenreVocabStatus(`Saved with ${body.conflicts.length} conflict(s) — see source line`, 'error');
        }
      } else {
        setGenreVocabStatus('Not saved — see the problems above', 'error');
      }
    })
    .catch(e => {
      setGenreVocabStatus('Save failed: ' + e.message, 'error');
      toast('Error', 'Could not save the vocabulary: ' + e.message, 'error');
    })
    .finally(() => {
      if (btn) {
        btn.disabled = false;
        btn.innerHTML = original;
      }
    });
  }

  function resetGenreVocabulary() {
    if (!confirm(
      'Reset the genre vocabulary to the shipped default?\n\n'
      + 'This DELETES your edited copy. The shipped default is restored, and future '
      + 'updates to it are picked up again.'
    )) {
      return;
    }
    fetch('/api/maintenance/genre-vocabulary/reset', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' }
    })
      .then(r => r.json())
      .then(data => {
        if (data.error) throw new Error(data.error);
        toast('Genre Vocabulary', 'Reset to the shipped default.', 'success');
        loadGenreVocabulary();
      })
      .catch(e => toast('Error', 'Could not reset the vocabulary: ' + e.message, 'error'));
  }

  /* ── Genre Vocabulary table view ──────────────────────────────────────────
     The textarea stays the storage format; this renders the SAME text into a
     searchable table so entries can be browsed by id/display/parent/alias
     instead of scrolled. Parsing is defensive: while the user types invalid
     JSON the table keeps the last good render rather than blanking. */
  function genreVocabularyEntries() {
    const text = (document.getElementById('genre_vocab_text') || {}).value || '';
    if (!text.trim()) return null;
    let parsed;
    try {
      parsed = JSON.parse(text);
    } catch (e) {
      return null;
    }
    if (Array.isArray(parsed)) return parsed;
    for (const key of ['genres', 'entries', 'items']) {
      if (parsed && Array.isArray(parsed[key])) return parsed[key];
    }
    return null;
  }

  function renderGenreVocabularyTable() {
    const body = document.getElementById('genre_vocab_table_body');
    const count = document.getElementById('genre_vocab_table_count');
    if (!body) return;

    const entries = genreVocabularyEntries();
    if (entries === null) {
      if (!body.dataset.rendered) {
        body.innerHTML = '<tr><td colspan="5" class="text-muted small">Load the vocabulary to browse it.</td></tr>';
      }
      if (count) count.textContent = '';
      return;
    }

    const q = ((document.getElementById('genre_vocab_search') || {}).value || '').trim().toLowerCase();
    const rows = entries.filter(function (entry) {
      if (!q) return true;
      const hay = [
        entry.id, entry.display, entry.parent,
        (entry.aliases || []).join(' '),
      ].join(' ').toLowerCase();
      return hay.indexOf(q) !== -1;
    });

    if (count) {
      count.textContent = q
        ? `${rows.length} of ${entries.length} entries`
        : `${entries.length} entries`;
    }

    if (rows.length === 0) {
      body.innerHTML = '<tr><td colspan="5" class="text-muted small">Nothing matches that filter.</td></tr>';
      body.dataset.rendered = '1';
      return;
    }

    const esc = function (v) {
      return String(v === null || v === undefined ? '' : v)
        .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
    };
    body.innerHTML = rows.map(function (entry) {
      const aliases = (entry.aliases || []).map(esc).join(', ');
      return '<tr>'
        + `<td class="font-monospace small">${esc(entry.id)}</td>`
        + `<td>${esc(entry.display)}</td>`
        + `<td class="small">${entry.parent ? esc(entry.parent) : '<span class="text-muted">— root —</span>'}</td>`
        + `<td class="small text-center">${esc(entry.specificity)}</td>`
        + `<td class="small text-muted">${aliases || '—'}</td>`
        + '</tr>';
    }).join('');
    body.dataset.rendered = '1';
  }

  function initGenreVocabularyViews() {
    const tableBtn = document.getElementById('genre_vocab_view_table');
    const jsonBtn = document.getElementById('genre_vocab_view_json');
    const tableWrap = document.getElementById('genre_vocab_table_wrap');
    const jsonWrap = document.getElementById('genre_vocab_json_wrap');
    if (!tableBtn || !jsonBtn || !tableWrap || !jsonWrap) return;

    const show = function (which) {
      const table = which === 'table';
      tableWrap.classList.toggle('d-none', !table);
      jsonWrap.classList.toggle('d-none', table);
      tableBtn.classList.toggle('active', table);
      jsonBtn.classList.toggle('active', !table);
      if (table) renderGenreVocabularyTable();
    };
    tableBtn.addEventListener('click', function () { show('table'); });
    jsonBtn.addEventListener('click', function () { show('json'); });

    const search = document.getElementById('genre_vocab_search');
    if (search) search.addEventListener('input', renderGenreVocabularyTable);

    const text = document.getElementById('genre_vocab_text');
    if (text) text.addEventListener('input', function () {
      if (!jsonWrap.classList.contains('d-none')) return;
      renderGenreVocabularyTable();
    });
  }

  document.addEventListener('DOMContentLoaded', function () {
    initGenreVocabularyViews();
    const vocabLoad = document.getElementById('genre_vocab_load');
    if (vocabLoad) {
      vocabLoad.addEventListener('click', loadGenreVocabulary);
      loadGenreVocabulary();
    }
    const vocabValidate = document.getElementById('genre_vocab_validate');
    if (vocabValidate) vocabValidate.addEventListener('click', validateGenreVocabulary);
    const vocabSave = document.getElementById('genre_vocab_save');
    if (vocabSave) vocabSave.addEventListener('click', saveGenreVocabulary);
    const vocabReset = document.getElementById('genre_vocab_reset');
    if (vocabReset) vocabReset.addEventListener('click', resetGenreVocabulary);
  });

  window.loadGenreVocabulary = loadGenreVocabulary;
  window.validateGenreVocabulary = validateGenreVocabulary;
  window.saveGenreVocabulary = saveGenreVocabulary;
  window.resetGenreVocabulary = resetGenreVocabulary;
})();

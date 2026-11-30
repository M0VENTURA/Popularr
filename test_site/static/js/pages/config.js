/* ==========================================================================
   static/js/pages/config.js
   Config page — config collection, save, raw YAML editor, multi-user
   management, Essentia model download, upcoming-release sources, retry
   scheduler.

   Load order:
       utils/dom.js  →  utils/api.js  →  utils/poller.js
       ui/toast.js  →  ui/modal.js  →  ui/confirm.js  →  ui/button-state.js
       config.js

   ── DELIBERATELY PRESERVED VERBATIM ───────────────────────────────────────
   `buildConfigObject()` (~410 lines) is copied UNCHANGED from the original.
   It is a field-by-field transcription of the YAML schema — every
   getValue('some_id', default) maps one form input to one config key.
   There is no logic in it to improve, and a mechanical rewrite risks
   silently dropping or mistyping a key, which would wipe that setting on
   the next save. Same reasoning applies to SECTION_LABELS,
   validateNumericBounds, the file-name format preview, the user-card
   builders, and the entire upcoming-sources UI: all carried over as-is.

   What changed is everything AROUND them.

   ── WHAT WAS REMOVED ──────────────────────────────────────────────────────
     showToast     → ui/toast.js (see note below on the shim)
     escapeHtml    → utils/dom.js

   NOTE ON escapeHtml: this file's version was the CORRECT one — a regex map
   escaping & < > " ' — unlike the createTextNode+innerHTML variants that
   were found in main.js, dashboard.js, playlists_index.js and
   upcoming_releases.js, all of which left quotes unescaped. utils/dom.js
   adopted THIS implementation, so behaviour here is unchanged.

   NOTE ON showToast: config.js's version was bound to a #configToast
   element (a Bootstrap Toast) and shadowed main.js's global toast, because
   config.js loaded after main.js. It also silently no-opped when
   #configToast was absent (`if (!toastEl) return;`). ui/toast.js builds its
   own container and does not depend on any page-specific markup, so the
   #configToast element in config.html is now unused and can be deleted.
   showToast(title, message, type) below is kept as a thin shim over
   ui/toast.js so the ~40 call sites in the preserved blocks did not need to
   be individually rewritten.

   ── BUGS FIXED ────────────────────────────────────────────────────────────
   1. THE ESSENTIA DOWNLOAD POLL RETRIED FOREVER.
          .catch(() => {
            _essentiaDownloadPollTimer = setTimeout(pollEssentiaDownloadStatus, 3000);
          });
      No attempt cap, on EITHER the success path (which also rescheduled
      itself indefinitely while status was "downloading") or the error path.
      If the endpoint 404'd, or the download finished but the status route
      errored, this polled every 2–3 seconds for the life of the page. It is
      now a managed poller with a ~20-minute ceiling that also stops on
      teardown.

   2. saveConfig HELD TWO COMPETING TIMEOUTS. A 45s AbortController on the
      fetch AND a 60s `safetyReset` that force-restored the button. The
      second existed only because the promise chain could break without the
      first firing. api.postJson resolves or rejects exactly once, and
      buttonState.withBusy restores in a `finally`, so both are gone.

   3. saveRawYaml TREATED EVERY RESPONSE AS SUCCESS.
          fetch(url, {...}).then(() => { showToast('Success', ...) })
      No `response.ok` check — the .then fires on a 500 just as readily as a
      200, so a rejected YAML save reported "Configuration saved
      successfully" and closed the modal. Now checks the response.

   4. toggleSyncRatingsToAllUsers reverted its checkbox on a rejected
      response but NOT on a thrown network error — one of its two catch
      paths left the toggle showing a state that was never actually saved.
      Both paths revert now.
   ========================================================================== */

(function (global) {
  'use strict';

  const ESSENTIA_POLL_MS = 2000;
  const ESSENTIA_MAX_POLLS = 600;      // ~20 minutes
  const SAVE_TIMEOUT_MS = 45000;

  let essentiaPoller = null;

  function esc(value) {
    return (global.escapeHtml || ((v) => String(v == null ? '' : v)))(value);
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
      pollPopularityExport(data.job.id);
    } catch (error) {
      if (out) out.innerHTML = '<span class="text-danger">' + esc(String(error)) + '</span>';
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function pollPopularityExport(jobId) {
    try {
      const resp = await fetch(POPULARITY_EXPORT_STATUS + encodeURIComponent(jobId), { cache: 'no-store' });
      const data = await resp.json().catch(() => null);
      if (!data || !data.job) return;
      renderPopularityExport(data.job);
      if (data.job.status === 'pending' || data.job.status === 'running') {
        setTimeout(function () { pollPopularityExport(jobId); }, 1500);
      }
    } catch (_error) {
      // A failed poll is not a failed export.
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

  /**
   * Re-evaluate every track's final genres from the evidence already stored in
   * the database (no provider calls). Writes only the `genres` column.
   */
  async function runGenreResync(dryRun) {
    const out = document.getElementById('genre_resync_output');
    const setOut = (html) => { if (out) out.innerHTML = html; };

    if (!dryRun && !confirm(
      'Re-evaluate genres for every track from the stored genre evidence?\n\n' +
      'This rewrites the genres column and retags ONLY the files whose genres actually change, then requests a Navidrome rescan so the new tags are picked up. No provider calls are made.\n\n' +
      'Run Preview first if you have not.'
    )) {
      return;
    }

    const btns = [
      document.getElementById('genre_resync_preview_btn'),
      document.getElementById('genre_resync_apply_btn')
    ].filter(Boolean);
    btns.forEach(b => { b.disabled = true; });
    setOut(dryRun ? 'Calculating genre preview…' : 'Re-evaluating genres…');

    try {
      const limitRaw = document.getElementById('genre_resync_limit_tracks')?.value;
      const limit = parseInt(limitRaw || '0', 10);
      const body = { dry_run: !!dryRun };
      if (Number.isFinite(limit) && limit > 0) body.limit_tracks = limit;

      const resp = await fetch('/api/genres/resync', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body)
      });
      const data = await resp.json();
      if (!resp.ok || data.error) {
        setOut('<span class="text-danger">' + esc(data.error || ('HTTP ' + resp.status)) + '</span>');
        return;
      }

      const changed = Array.isArray(data.changed_tracks) ? data.changed_tracks : [];
      const rows = changed.slice(0, 200).map(t => {
        const label = (t.artist ? t.artist + ' — ' : '') + (t.album || '');
        return '<tr><td>' + esc(t.title || '') + '</td>'
          + '<td class="text-muted">' + esc(label) + '</td>'
          + '<td>' + esc(t.before || '—') + '</td>'
          + '<td><strong>' + esc(t.after || '—') + '</strong></td></tr>';
      }).join('');

      setOut(
        '<div class="alert alert-' + (dryRun ? 'info' : 'success') + ' py-2 mb-2">'
        + (dryRun ? '<strong>Preview only — nothing was written.</strong> ' : '<strong>Genres re-evaluated.</strong> ')
        + data.tracks + ' tracks, ' + data.with_evidence + ' with stored evidence, '
        + '<strong>' + data.changed + '</strong> genre set(s) ' + (dryRun ? 'would change' : 'changed')
        + ' in ' + data.seconds + 's.'
        + (data.skipped_no_evidence
          ? ' ' + data.skipped_no_evidence + ' had no stored evidence and were left alone.'
          : '')
        + (!dryRun
          ? ' <strong>' + (data.files_written || 0) + '</strong> file(s) written'
            + (data.files_failed ? ', ' + data.files_failed + ' failed' : '')
            + (data.navidrome_rescan === false ? ' — Navidrome rescan not requested.' : '')
          : '')
        + '</div>'
        + (rows
          ? '<div style="max-height:24rem;overflow:auto"><table class="table table-sm table-striped mb-0">'
            + '<thead><tr><th>Track</th><th>Album</th><th>Before</th><th>After</th></tr></thead>'
            + '<tbody>' + rows + '</tbody></table></div>'
            + (changed.length > 200
              ? '<div class="text-muted mt-1">Showing first 200 of ' + changed.length + '.</div>'
              : '')
          : '<div class="text-muted">No genre changes.</div>')
      );
    } catch (err) {
      setOut('<span class="text-danger">' + esc(String(err)) + '</span>');
    } finally {
      btns.forEach(b => { b.disabled = false; });
    }
  }

  /**
   * STEP 1 of the genre → playlist resync: report what would change, write
   * nothing.
   *
   * ⚠️ THE ENDPOINT RETURNS 202, NOT THE RESULT.
   *
   * A full-library preview takes ~2 minutes on 69k tracks — longer than a
   * reverse proxy will hold a request open. Waiting inline meant the gateway
   * answered with its own HTML error page, which is exactly the reported
   * "SyntaxError: Unexpected token '<', "<!DOCTYPE "... is not valid JSON".
   * The work runs on a worker thread and the result arrives via the preview
   * status poll below.
   */
  async function runGenrePlaylistPreview() {
    const out = document.getElementById('genre_playlist_resync_output');
    const stateEl = document.getElementById('genre_playlist_resync_state');
    const previewBtn = document.getElementById('genre_playlist_resync_preview_btn');
    const applyBtn = document.getElementById('genre_playlist_resync_apply_btn');
    const setOut = (html) => { if (out) out.innerHTML = html; };
    const setState = (text) => { if (stateEl) stateEl.textContent = text || ''; };

    const limitRaw = document.getElementById('genre_playlist_resync_limit')?.value;
    const limit = parseInt(limitRaw || '0', 10);
    const body = {};
    if (Number.isFinite(limit) && limit > 0) body.limit_tracks = limit;

    [previewBtn, applyBtn].filter(Boolean).forEach(b => { b.disabled = true; });
    setState('Comparing…');
    setOut('<span class="text-muted">Recomputing genres and comparing playlists… '
      + 'this can take a couple of minutes on a large library.</span>');

    try {
      const resp = await fetch('/api/genres/playlist-resync/preview', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      // A gateway/error page is not JSON — surface it as the failure it is
      // rather than letting resp.json() throw a bare SyntaxError.
      const ctype = resp.headers.get('Content-Type') || '';
      if (!ctype.includes('application/json')) {
        setOut('<span class="text-danger">The server did not return JSON (HTTP '
          + resp.status + '). It may still be running — check the dashboard.</span>');
        setState('Preview failed');
        if (previewBtn) previewBtn.disabled = false;
        return;
      }
      const data = await resp.json();
      if (!resp.ok || data.ok === false) {
        // 409 = already running; that is not an error worth alarming about.
        setOut('<span class="text-' + (resp.status === 409 ? 'warning' : 'danger') + '">'
          + esc(data.error || ('HTTP ' + resp.status)) + '</span>');
        setState(resp.status === 409 ? 'Already running' : 'Preview failed');
        if (previewBtn) previewBtn.disabled = false;
        if (resp.status === 409) pollGenrePlaylistPreview(false);
        return;
      }
      // 202 ACCEPTED — poll until the worker publishes its result.
      pollGenrePlaylistPreview(false);
    } catch (err) {
      setOut('<span class="text-danger">' + esc(String(err)) + '</span>');
      setState('Preview failed');
      if (previewBtn) previewBtn.disabled = false;
    }
  }

  /** Poll the background preview and render its result when it finishes. */
  async function pollGenrePlaylistPreview(silent) {
    const out = document.getElementById('genre_playlist_resync_output');
    const stateEl = document.getElementById('genre_playlist_resync_state');
    const previewBtn = document.getElementById('genre_playlist_resync_preview_btn');
    const applyBtn = document.getElementById('genre_playlist_resync_apply_btn');
    const setOut = (html) => { if (out) out.innerHTML = html; };
    const setState = (text) => { if (stateEl) stateEl.textContent = text || ''; };

    try {
      const resp = await fetch('/api/genres/playlist-resync/preview/status', { cache: 'no-store' });
      if (!(resp.headers.get('Content-Type') || '').includes('application/json')) {
        setState('Preview status unavailable');
        if (previewBtn) previewBtn.disabled = false;
        return;
      }
      const data = await resp.json();
      if (!data || data.ok === false) {
        setState('');
        if (previewBtn) previewBtn.disabled = false;
        return;
      }
      if (data.is_running) {
        const pct = Math.round(Number(data.percent_complete || 0));
        setState((data.current_stage || 'Comparing…')
          + (pct ? ' · ' + pct + '%' : '')
          + (data.current_item ? ' · ' + data.current_item : ''));
        setTimeout(function () { pollGenrePlaylistPreview(false); }, 1500);
        return;
      }

      const result = data.resync_result || null;

      // ⚠️⚠️ A FINISHED PREVIEW SURVIVES NAVIGATION.
      //
      // Reported: "if I navigate away from the page it forgets the preview …
      // so I don't need to keep running preview". The result was never lost —
      // it is stored on the progress row server-side
      // (``scan_states.extra_data.resync_result``) — but this function returned
      // EARLY in ``silent`` mode ("a stale finished row: leave the card
      // untouched"), so the one case it discarded was the one worth keeping.
      //
      // Restoring it is safe: Apply RECOMPUTES server-side (it never consumes
      // the preview payload), so an older preview can only ever DESCRIBE the
      // current state — it cannot cause an outdated write. The completion time
      // is shown so a day-old preview is obvious rather than trusted blindly.
      if (silent) {
        if (data.status === 'complete' && result) {
          if (_claimResyncCard(data.last_updated)) {
            renderGenrePlaylistPreview(result, data.seconds, data.last_updated);
            if (applyBtn) applyBtn.disabled = false;
            setState('Preview ready');
          }
        } else if (data.status === 'failed' && _claimResyncCard(data.last_updated)) {
          setState('Last preview failed');
          setOut('<div class="alert alert-danger py-2 mb-0">'
            + esc(data.error || 'Preview failed — see the logs.')
            + _resyncWhen(data.last_updated) + '</div>');
        }
        return;
      }

      if (previewBtn) previewBtn.disabled = false;

      if (data.status === 'failed') {
        if (!_claimResyncCard(data.last_updated)) return;
        setState('Preview failed');
        setOut('<div class="alert alert-danger py-2 mb-0">'
          + esc(data.error || 'Preview failed — see the logs.')
          + _resyncWhen(data.last_updated) + '</div>');
        return;
      }

      if (!result) {
        setState('');
        return;
      }
      // Paint only if this result is the newest thing that has happened.
      if (!_claimResyncCard(data.last_updated)) return;
      renderGenrePlaylistPreview(result, data.seconds, data.last_updated);
      // The apply may only proceed once the user has SEEN the preview.
      if (applyBtn) applyBtn.disabled = false;
      setState('Preview ready');
    } catch (_err) {
      setState('');
      if (previewBtn) previewBtn.disabled = false;
    }
  }

  /**
   * " · computed <time>" for a restored result, or '' when unknown.
   *
   * The preview has no input fingerprint, so its AGE is the honest signal that
   * it may predate the library's current state. Shown, never enforced.
   */
  function _resyncWhen(iso) {
    if (!iso) return '';
    const when = new Date(iso);
    if (isNaN(when.getTime())) return '';
    return ' <span class="text-muted">· computed '
      + esc(when.toLocaleString()) + '</span>';
  }

  /**
   * A warning banner when the job's PLAYLIST phase was deferred.
   *
   * ⚠️ Reported: "the covers collection still has 3 star songs in it after
   * running the rebuild". ``sync_playlist_by_name`` defers every playlist write
   * while a Navidrome import runs and reports ``skipped`` — which counted as
   * success, so the job claimed a full rebuild having written nothing. The
   * server now waits for the import and flags a deferral; this is how the user
   * finds out that the playlists may not have changed.
   */
  function _resyncDeferredNote(result) {
    if (!result || !result.playlists_deferred) return '';
    return '<div class="alert alert-warning py-2 mt-2 mb-0">'
      + '<i class="bi bi-exclamation-triangle me-1"></i>'
      + esc(result.warning
        || 'A Navidrome import was running, so playlist updates were deferred.')
      + '</div>';
  }

  /**
   * Epoch of the result currently painted into the resync card.
   *
   * ⚠️ THE PREVIEW AND THE APPLY SHARE ONE CARD. On page load BOTH progress
   * rows are polled (each is restored independently), and their fetches finish
   * in whatever order the network gives them — so without this the card would
   * flicker between "Preview ready" and "Resync complete" depending on timing.
   * Only the NEWER result may paint: the last thing the user ran is the thing
   * worth showing.
   */
  let _resyncCardStamp = 0;

  function _claimResyncCard(iso) {
    const parsed = iso ? new Date(iso).getTime() : 0;
    const stamp = isNaN(parsed) ? 0 : parsed;
    if (stamp < _resyncCardStamp) return false;
    _resyncCardStamp = stamp;
    return true;
  }

  /** Render a completed preview payload into the card. */
  function renderGenrePlaylistPreview(data, seconds, completedAt) {
    const out = document.getElementById('genre_playlist_resync_output');
    if (!out) return;

    const g = data.genre_changes || {};
    const summary = data.summary || {};
    const genreRows = (g.tracks_detail || []).slice(0, 100).map(t => {
      const label = (t.artist ? t.artist + ' — ' : '') + (t.album || '');
      return '<tr><td>' + esc(t.title || '') + '</td>'
        + '<td class="text-muted">' + esc(label) + '</td>'
        + '<td>' + esc(t.before || '—') + '</td>'
        + '<td><strong>' + esc(t.after || '—') + '</strong></td></tr>';
    }).join('');

    const playlistRows = (data.playlist_changes || []).slice(0, 100).map(p => {
      const badge = p.is_clear
        ? '<span class="badge bg-warning text-dark">clear</span>'
        : (p.is_new ? '<span class="badge bg-info text-dark">new</span>' : '');
      return '<tr><td>' + esc(p.name) + ' ' + badge + '</td>'
        + '<td class="text-end">' + p.count_before + ' &rarr; <strong>' + p.count_after + '</strong></td>'
        + '<td class="text-success">+' + (p.added || []).length + '</td>'
        + '<td class="text-danger">-' + (p.removed || []).length + '</td></tr>';
    }).join('');

    out.innerHTML =
      '<div class="alert alert-info py-2 mb-2">'
      + '<strong>Preview only — nothing was written.</strong> '
      + (g.changed || 0) + ' of ' + (g.tracks || 0) + ' track(s) would have their genres changed. '
      + (summary.playlists_touched || 0) + ' genre playlist(s) would change'
      + (summary.playlists_cleared ? ' (' + summary.playlists_cleared + ' cleared)' : '')
      + (summary.playlists_created ? ' (' + summary.playlists_created + ' created)' : '')
      + ' — +' + (summary.tracks_gained || 0) + ' / -' + (summary.tracks_removed || 0) + ' tracks.'
      + _resyncWhen(completedAt)
      + '</div>'
      + (playlistRows
        ? '<div class="fw-semibold mt-2">Playlists</div>'
          + '<div style="max-height:18rem;overflow:auto"><table class="table table-sm table-striped mb-0">'
          + '<thead><tr><th>Playlist</th><th class="text-end">Tracks</th><th>Gains</th><th>Losses</th></tr></thead>'
          + '<tbody>' + playlistRows + '</tbody></table></div>'
        : '<div class="text-muted mt-2">No playlist membership changes.</div>')
      + (genreRows
        ? '<div class="fw-semibold mt-3">Tracks whose genres would change</div>'
          + '<div style="max-height:24rem;overflow:auto"><table class="table table-sm table-striped mb-0">'
          + '<thead><tr><th>Track</th><th>Album</th><th>Before</th><th>After</th></tr></thead>'
          + '<tbody>' + genreRows + '</tbody></table></div>'
          + ((g.tracks_detail || []).length > 100
            ? '<div class="text-muted mt-1">Showing first 100 of ' + g.tracks_detail.length + '.</div>'
            : '')
        : '')
      + ((data.unmanaged_playlists || []).length
        ? '<div class="text-muted mt-2">Not managed by this resync: '
          + esc(data.unmanaged_playlists.slice(0, 10).join(', '))
          + (data.unmanaged_playlists.length > 10 ? ' …' : '') + '</div>'
        : '');
  }

  /**
   * STEP 2: start the background apply, then poll its progress row.
   *
   * The job writes the genres and rebuilds the playlists on a worker thread, so
   * the request returns 202 immediately. Progress is read from the same
   * ``scan_states`` row the dashboard polls, and is ALSO visible there as
   * "Genre / Playlist Resync".
   */
  async function runGenrePlaylistApply() {
    const out = document.getElementById('genre_playlist_resync_output');
    const stateEl = document.getElementById('genre_playlist_resync_state');
    const previewBtn = document.getElementById('genre_playlist_resync_preview_btn');
    const applyBtn = document.getElementById('genre_playlist_resync_apply_btn');
    const setOut = (html) => { if (out) out.innerHTML = html; };
    const setState = (text) => { if (stateEl) stateEl.textContent = text || ''; };

    if (!confirm(
      'Apply the previewed changes?\n\n' +
      'This rewrites the genres column, retags ONLY the files whose genres actually change, then rebuilds the genre playlists on Navidrome. No provider calls are made.\n\n' +
      'It runs in the background — progress appears here and on the dashboard.'
    )) {
      return;
    }

    const limitRaw = document.getElementById('genre_playlist_resync_limit')?.value;
    const limit = parseInt(limitRaw || '0', 10);
    const body = {};
    if (Number.isFinite(limit) && limit > 0) body.limit_tracks = limit;

    [previewBtn, applyBtn].filter(Boolean).forEach(b => { b.disabled = true; });
    setState('Starting…');

    try {
      const resp = await fetch('/api/genres/playlist-resync/apply', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      const data = await resp.json();
      if (!resp.ok || data.ok === false) {
        // 409 = already running; that is not an error worth alarming about.
        setOut('<span class="text-' + (resp.status === 409 ? 'warning' : 'danger') + '">'
          + esc(data.error || ('HTTP ' + resp.status)) + '</span>');
        setState('');
        if (applyBtn) applyBtn.disabled = false;
        if (previewBtn) previewBtn.disabled = false;
        return;
      }
      setOut('<div class="alert alert-success py-2 mb-0">'
        + 'Resync started in the background — it also appears on the dashboard.</div>');
      pollGenrePlaylistResync();
    } catch (err) {
      setOut('<span class="text-danger">' + esc(String(err)) + '</span>');
      setState('');
      if (applyBtn) applyBtn.disabled = false;
      if (previewBtn) previewBtn.disabled = false;
    }
  }

  /**
   * Poll the resync progress row until it stops running.
   *
   * ``silent`` is used for the page-load check: a run that finished BEFORE this
   * page was opened must not announce itself as though it just happened. Only a
   * currently-running job resumes the visible polling.
   */
  async function pollGenrePlaylistResync(silent) {
    const stateEl = document.getElementById('genre_playlist_resync_state');
    const out = document.getElementById('genre_playlist_resync_output');
    const previewBtn = document.getElementById('genre_playlist_resync_preview_btn');
    const applyBtn = document.getElementById('genre_playlist_resync_apply_btn');
    const setState = (text) => { if (stateEl) stateEl.textContent = text || ''; };

    try {
      const resp = await fetch('/api/genres/playlist-resync/status', { cache: 'no-store' });
      const data = await resp.json();
      if (!data || data.ok === false) {
        setState('');
        return;
      }
      const pct = Math.round(Number(data.percent_complete || 0));
      const phase = data.current_stage || '';
      const item = data.current_item || '';
      if (data.is_running) {
        setState(phase + (pct ? ' · ' + pct + '%' : '') + (item ? ' · ' + item : ''));
        // Keep the Apply button locked while a job runs.
        if (applyBtn) applyBtn.disabled = true;
        setTimeout(function () { pollGenrePlaylistResync(false); }, 1500);
        return;
      }
      // ⚠️ THE SAME RESTORE AS THE PREVIEW. A finished apply reported its
      // outcome on this progress row; navigating away threw it away, so
      // returning showed an empty card with no sign the run had happened.
      // Apply stays DISABLED here on purpose — its preview has been consumed,
      // so a fresh preview is required before running it again.
      if (silent) {
        if (data.status === 'failed' && _claimResyncCard(data.last_updated)) {
          setState('Last resync failed');
          if (out) {
            out.innerHTML = '<div class="alert alert-danger py-2 mb-0">'
              + esc(data.error || 'Resync failed — see the logs.')
              + _resyncWhen(data.last_updated) + '</div>';
          }
        } else if (data.status === 'complete') {
          const restored = data.resync_result || null;
          if (_claimResyncCard(data.last_updated)) {
            setState('Complete');
            if (out && restored) {
              out.innerHTML = '<div class="alert alert-success py-2 mb-0">'
                + '<strong>Resync complete.</strong> '
                + (restored.genres_changed || 0) + ' track genre set(s) updated, '
                + (restored.playlists_written || 0) + ' playlist(s) synced'
                + (restored.seconds ? ' in ' + restored.seconds + 's' : '') + '.'
                + _resyncWhen(data.last_updated) + '</div>'
                + _resyncDeferredNote(restored);
            }
          }
        }
        return;
      }
      // Finished (or failed) — restore the buttons.
      if (previewBtn) previewBtn.disabled = false;
      if (applyBtn) applyBtn.disabled = true;  // require a fresh preview
      const result = data.resync_result || null;
      if (!_claimResyncCard(data.last_updated)) return;
      if (data.status === 'failed') {
        setState('Failed');
        if (out) {
          out.innerHTML = '<div class="alert alert-danger py-2 mb-0">'
            + esc(data.error || 'Resync failed — see the logs.')
            + _resyncWhen(data.last_updated) + '</div>';
        }
        return;
      }
      setState('Complete');
      if (out && result) {
        out.innerHTML = '<div class="alert alert-success py-2 mb-0">'
          + '<strong>Resync complete.</strong> '
          + (result.genres_changed || 0) + ' track genre set(s) updated, '
          + (result.playlists_written || 0) + ' playlist(s) synced'
          + (result.seconds ? ' in ' + result.seconds + 's' : '') + '.'
          + _resyncWhen(data.last_updated) + '</div>'
          + _resyncDeferredNote(result);
      }
    } catch (_err) {
      setState('');
    }
  }

  // ── Excluded playlist artists ───────────────────────────────────────────

  let configExcludedArtists = [];

  function normaliseExcludedArtist(name) {
    return String(name || '').trim().toLowerCase();
  }

  function loadExcludedArtists() {
    const playlists = (global.pageConfig && global.pageConfig.playlists) || {};
    const fromConfig = playlists.excluded_artists || [];
    configExcludedArtists = Array.from(fromConfig)
      .map((a) => String(a).trim())
      .filter(Boolean);
    renderExcludedArtists();
  }

  function renderExcludedArtists() {
    const list = document.getElementById('excludedArtistsList');
    if (!list) return;
    list.innerHTML = '';
    if (configExcludedArtists.length === 0) {
      list.innerHTML = '<span class="text-muted small">No artists excluded.</span>';
      return;
    }
    configExcludedArtists.forEach((artist) => {
      const badge = document.createElement('span');
      badge.className = 'badge bg-secondary d-flex align-items-center gap-2';
      badge.innerHTML = `
        ${esc(artist)}
        <button type="button" class="btn-close btn-close-white" aria-label="Remove" onclick="removeExcludedArtist('${esc(String(artist).replace(/'/g, "\\'"))}')"></button>
      `;
      list.appendChild(badge);
    });
  }

  function addExcludedArtist() {
    const input = document.getElementById('newExcludedArtistInput');
    if (!input) return;
    const name = input.value.trim();
    if (!name) {
      showToast('Warning', 'Please enter an artist name', 'warning');
      return;
    }
    const key = normaliseExcludedArtist(name);
    if (configExcludedArtists.some((a) => normaliseExcludedArtist(a) === key)) {
      showToast('Warning', 'This artist is already excluded', 'warning');
      return;
    }
    configExcludedArtists.push(name);
    input.value = '';
    input.focus();
    renderExcludedArtists();
  }

  function removeExcludedArtist(name) {
    configExcludedArtists = configExcludedArtists.filter((a) => a !== name);
    renderExcludedArtists();
  }

  // ── Utility functions (preserved) ───────────────────────────────────────

  const DEFAULT_STRIP_KEYWORDS = [
    'remastered', 'remaster', 'remastered 2022', 'remastered 2023', 'remastered 2024',
    'remastered 2025', 'remastered 2021', 'remastered 2020', 'remastered 2019',
    'remastered 2018', 'remastered 2017', 'remastered 2016', 'remastered 2015',
    'remastered 2014', 'remastered 2013', 'remastered 2012', 'remastered 2011',
    'remastered 2010', 'remastered 2009', 'remastered 2008', 'remastered 2007',
    'remastered 2006', 'remastered 2005', 'remastered 2004', 'remastered 2003',
    'remastered 2002', 'remastered 2001', 'remastered 2000', 'remastered 1999',
    'remastered 1998', 'remastered 1997', 'remastered 1996', 'remastered 1995',
    'remastered 1994', 'remastered 1993', 'remastered 1992', 'remastered 1991',
    'remastered 1990', 'remastered 1989', 'remastered 1988', 'remastered 1987',
    'remastered 1986', 'remastered 1985', 'remastered 1984', 'remastered 1983',
    'remastered 1982', 'remastered 1981', 'remastered 1980',
    'radio edit', 'radio version', 'single edit', 'album version',
    'extended version', 'extended mix', 'club mix', 'dub mix',
    'instrumental', 'a cappella', 'karaoke version', 'backing track',
    'explicit', 'clean', 'bonus track', 'bonus', 'edit'
  ];

  // ── User context ─────────────────────────────────────────────────────────

  function setActiveUserContext(userIndex) {
    localStorage.setItem('selectedNavidromeUser', userIndex);
    const notice = document.getElementById('userContextNotice');
    if (notice) {
      notice.textContent = 'User context updated for this browser.';
      notice.classList.remove('d-none');
    }
  }

  // ── Search filter keywords ───────────────────────────────────────────────

  function initializeStripKeywords() {
    const config = global.pageConfig || {};
    const keywords = config.strip_parentheses_filters || [];
    const keywordsList = document.getElementById('stripKeywordsList');
    if (!keywordsList) return;
    const displayKeywords = keywords.length > 0 ? keywords : DEFAULT_STRIP_KEYWORDS;
    displayKeywords.forEach((keyword) => addKeywordBadge(keyword));
  }

  function addKeywordBadge(keyword) {
    const list = document.getElementById('stripKeywordsList');
    if (!list) return;
    const badge = document.createElement('span');
    badge.className = 'badge bg-primary d-flex align-items-center gap-2';
    badge.innerHTML = `
      ${esc(keyword)}
      <button type="button" class="btn-close btn-close-white" aria-label="Remove" onclick="removeKeywordBadge(this)"></button>
    `;
    list.appendChild(badge);
  }

  function removeKeywordBadge(btn) {
    const badge = btn.closest('.badge');
    if (badge) badge.remove();
  }

  function addStripKeyword() {
    const input = document.getElementById('newKeywordInput');
    if (!input) return;
    const keyword = input.value.trim().toLowerCase();
    if (!keyword) {
      showToast('Error', 'Please enter a keyword', 'warning');
      return;
    }
    const existingKeywords = Array.from(document.querySelectorAll('#stripKeywordsList .badge'))
      .map((el) => {
        const text = el.textContent.trim();
        return text.substring(0, text.length - 1).trim();
      });
    if (existingKeywords.map((k) => k.toLowerCase()).includes(keyword.toLowerCase())) {
      showToast('Warning', 'This keyword already exists', 'warning');
      return;
    }
    addKeywordBadge(keyword);
    input.value = '';
    input.focus();
  }

  function resetStripKeywords() {
    if (!confirm('Reset search filter keywords to system defaults?')) return;
    const list = document.getElementById('stripKeywordsList');
    if (!list) return;
    list.innerHTML = '';
    DEFAULT_STRIP_KEYWORDS.forEach((keyword) => addKeywordBadge(keyword));
    showToast('Success', 'Keywords reset to defaults', 'success');
  }

  document.addEventListener('keydown', function (e) {
    if (e.key === 'Enter' && document.activeElement && document.activeElement.id === 'newKeywordInput') {
      e.preventDefault();
      addStripKeyword();
    }
  });

  // ── Field readers ────────────────────────────────────────────────────────
  //
  // ⚠️ IIFE SCOPE ON PURPOSE — do NOT move these back inside
  // buildConfigObject().
  //
  // `collectGenreSelectionConfig()` is a SIBLING of buildConfigObject, not a
  // nested helper: it is defined further down (GENRE SELECTION ENGINE) and
  // called from *inside* buildConfigObject as
  // ``selection: collectGenreSelectionConfig()``. JavaScript resolves a free
  // variable against where the function is DEFINED, not where it is CALLED — so
  // while these lived inside buildConfigObject the collector could not see them,
  // and EVERY Config save died with
  //
  //     Could not collect config: getValue is not defined
  //
  // Declaring them once, here, makes them visible to every collector in this
  // module including buildConfigObject itself, which needs no other change.
  function getValue(id, defaultValue) {
    const el = document.getElementById(id);
    return el ? el.value : (defaultValue || '');
  }

  function getChecked(id, defaultValue) {
    const el = document.getElementById(id);
    return el ? el.checked : (defaultValue || false);
  }

  function parseNumber(id, defaultValue) {
    const el = document.getElementById(id);
    if (!el) return defaultValue;
    const v = parseFloat(el.value);
    return Number.isNaN(v) ? defaultValue : v;
  }

  // ── Build config object ─────────────────────────────────────────────────
  //
  // PRESERVED VERBATIM from the original file. See the header note: this is
  // a transcription of the YAML schema, not logic. Do not "tidy" it — a
  // dropped or renamed key silently wipes that setting on the next save.

  function collectFeatureFieldOverrides() {
    // Reads the Features & Weights card's `.feature-field` inputs (rendered
    // by config.html from config.features). Merged into the saved config so
    // a change there survives EITHER save button — before this, the main
    // Save Configuration button silently discarded feature-card edits.
    const overrides = {};
    document.querySelectorAll('.feature-field').forEach((input) => {
      const key = input.name.replace('feature_', '');
      let val = input.value;
      if (input.tagName === 'SELECT') {
        if (val === 'true' || val === 'false') val = (val === 'true');
      } else if (global.pageConfig && global.pageConfig.features && Array.isArray(global.pageConfig.features[key])) {
        val = val.split(',').map((s) => s.trim()).filter(Boolean);
      } else if (!isNaN(val) && val !== '') {
        val = Number(val);
      }
      overrides[key] = val;
    });
    return overrides;
  }

  // Features keys inherited from the old system — hidden from the UI and
  // dropped from the saved config so they stop accumulating in config.yaml.
  const LEGACY_FEATURE_KEYS = ['dry_run', 'sync', 'force', 'verbose', 'perpetual', 'batchrate', 'full_scan', 'auto_boot_navidrome_scan', 'artist'];

  function buildConfigObject() {
    // Scheduled-job settings are collected below but live under a nested
    // shape, so bind the existing section once instead of re-reading
    // global.pageConfig at every level.
    const _sched = (global.pageConfig && global.pageConfig.scheduler) || {};
    const _schedJobs = _sched.jobs || {};

    const navidrome_users = [];
    document.querySelectorAll('.user-card').forEach((card) => {
      const user = {
        user: card.querySelector('.user-nav-username').value,
        display_name: card.querySelector('.user-display-name').value,
        base_url: card.querySelector('.user-nav-url').value,
        pass: card.querySelector('.user-nav-password').value,
        lastfm_username: card.querySelector('.user-lastfm-username').value,
        listenbrainz_user_token: card.querySelector('.user-listenbrainz-token').value
      };
      if (user.user && user.base_url) {
        navidrome_users.push(user);
      }
    });

    const config = {
      navidrome_users: navidrome_users,
      matching: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.matching) || {},
        {
          fuzzy_threshold: parseFloat(getValue('matching_fuzzy_threshold', '0.80')) || 0.80,
          score_threshold: parseFloat(getValue('matching_score_threshold', '0.60')) || 0.60
        }
      ),
      // Merged over pageConfig so the scan-logging sub-blocks
      // (logging.progress/results/playlists/diagnostics) that this page does not
      // render survive a save. A bare literal deleted them on every save.
      logging: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.logging) || {},
        {
          level: getValue('log_level', 'info').toLowerCase(),
          progress: Object.assign(
            {},
            ((global.pageConfig && global.pageConfig.logging
              && global.pageConfig.logging.progress) || {}),
            {
              show_track_starts: getChecked('log_show_track_starts', true),
              show_track_completions: getChecked('log_show_track_completions', true),
              heartbeat_seconds: (() => {
                const raw = parseInt(getValue('log_heartbeat_seconds', '15'), 10);
                return Number.isFinite(raw) ? Math.max(1, Math.min(3600, raw)) : 15;
              })()
            }
          ),
          results: Object.assign(
            {},
            ((global.pageConfig && global.pageConfig.logging
              && global.pageConfig.logging.results) || {}),
            {
              show_final_ratings: getChecked('log_show_final_ratings', true),
              show_final_genres: getChecked('log_show_final_genres', true),
              show_provisional_scores: getChecked('log_show_provisional_scores', false),
              genre_display: getValue('log_genre_display', 'defaults_with_exceptions') || 'defaults_with_exceptions'
            }
          ),
          playlists: Object.assign(
            {},
            ((global.pageConfig && global.pageConfig.logging
              && global.pageConfig.logging.playlists) || {}),
            {
              show_created: getChecked('log_show_created', true),
              show_updated: getChecked('log_show_updated', true),
              show_failed: getChecked('log_show_failed', true),
              show_unchanged_individually: getChecked('log_show_unchanged', false)
            }
          ),
          diagnostics: Object.assign(
            {},
            ((global.pageConfig && global.pageConfig.logging
              && global.pageConfig.logging.diagnostics) || {}),
            {
              provider_payloads: getChecked('log_provider_payloads', false)
            }
          )
        }
      ),
      slskd: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.slskd) || {},
        {
          enabled: getChecked('slskd_enabled'),
          web_url: getValue('slskd_web_url'),
          api_key: getValue('slskd_api_key'),
          // Stale-search cleanup cadence: run it once every N searches rather
          // than before every one.  0 DISABLES it ("never"), which is why this
          // is NOT guarded with `|| 10` — that would turn 0 back into 10.
          search_cleanup_interval: (() => {
            const raw = parseInt(getValue('slskd_search_cleanup_interval', '10'), 10);
            return Number.isFinite(raw) ? Math.max(0, raw) : 10;
          })(),
          timeouts: Object.assign(
            {},
            ((global.pageConfig && global.pageConfig.slskd && global.pageConfig.slskd.timeouts) || {}),
            {
              min_retry_delay_minutes: parseInt(getValue('slskd_min_retry_delay', '60')) || 60,
              long_retry_delay_minutes: parseInt(getValue('slskd_long_retry_delay', '1440')) || 1440,
              remotely_queued_timeout_minutes: parseInt(getValue('slskd_remotely_queued_timeout', '60')) || 60,
              active_state_timeout_minutes: parseInt(getValue('slskd_active_timeout', '240')) || 240,
              inter_item_delay_seconds: parseInt(getValue('slskd_inter_item_delay', '5')) || 5
            }
          )
        }
      ),
      wikidata: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.wikidata) || {},
        {
          musician_terms: getValue('wikidata_musician_terms', '')
            .split(',')
            .map((term) => term.trim())
            .filter(Boolean)
        }
      ),
      queue: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.queue) || {},
        {
          matching: Object.assign(
            {},
            ((global.pageConfig && global.pageConfig.queue && global.pageConfig.queue.matching) || {}),
            {
              threshold: parseFloat(getValue('queue_match_threshold', '0.65')) || 0.65,
              partial_match: parseFloat(getValue('queue_match_partial', '0.7')) || 0.7,
              strict_duration_sec: parseInt(getValue('queue_strict_duration', '2')) || 2,
              tolerance_duration_sec: parseInt(getValue('queue_tolerance_duration', '5')) || 5,
              detect_live_tracks: getChecked('queue_detect_live', true),
              detect_remix_tracks: getChecked('queue_detect_remix', true),
              detect_compilations: getChecked('queue_detect_compilations', true)
            }
          ),
          search_backoff_hours: getValue('queue_search_backoff_hours', '4, 12, 24')
            .split(',').map((s) => parseInt(s.trim(), 10))
            .filter((n) => !isNaN(n) && n > 0),
          failure_retry_delay_minutes: parseInt(getValue('queue_failure_retry_delay_minutes', '30')) || 30,
          pre_release_retry_weekday: parseInt(getValue('queue_pre_release_retry_weekday', '4')) || 4,
          miss_retry_weekday: parseInt(getValue('queue_miss_retry_weekday', '3')) || 3,
          miss_retry_time: getValue('queue_miss_retry_time', '18:00'),
          search_max_wait_seconds: parseNumber('queue_search_max_wait_seconds', 150),
          fallback_search_max_wait_seconds: parseNumber('queue_fallback_search_max_wait_seconds', 20),
          search_empty_abort_seconds: parseNumber('queue_search_empty_abort_seconds', 90),
          search_empty_shrink_after: parseNumber('queue_search_empty_shrink_after', 4),
          search_shrunken_wait_seconds: parseNumber('queue_search_shrunken_wait_seconds', 8),
          // Auto-restart of a STOPPED queue processor. Cooldown is floored here
          // as well as server-side, so a typed 0 cannot be saved as "restart in
          // a tight loop" and then be silently clamped on load.
          auto_restart: Object.assign(
            {},
            ((global.pageConfig && global.pageConfig.queue && global.pageConfig.queue.auto_restart) || {}),
            {
              enabled: getChecked('queue_auto_restart_enabled', true),
              cooldown_seconds: Math.max(30, parseInt(getValue('queue_auto_restart_cooldown_seconds', '300'), 10) || 300)
            }
          )
        }
      ),
      lastfm: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.lastfm) || {},
        {
          min_artist_plays: parseInt(getValue('lastfm_min_artist_plays', '20')) || 20,
          min_similarity_score: parseFloat(getValue('lastfm_min_similarity', '0.46')) || 0.46,
          max_similar_per_artist: parseInt(getValue('lastfm_max_similar', '5')) || 5,
          max_albums_per_artist: parseInt(getValue('lastfm_max_albums', '5')) || 5,
          recent_months: parseInt(getValue('lastfm_recent_months', '3')) || 3,
          cache_ttl_hours: parseInt(getValue('lastfm_cache_ttl', '24')) || 24,
          max_retries: parseInt(getValue('lastfm_max_retries', '3')) || 3,
          retry_backoff: parseFloat(getValue('lastfm_retry_backoff', '1.5')) || 1.5,
          rate_limit_delay: parseFloat(getValue('lastfm_rate_limit', '0.5')) || 0.5,
          // ⚠️ 0 is a MEANINGFUL value here ("unlimited"), so it must survive
          // the `|| fallback` idiom every other field above uses.
          daily_call_limit: (() => {
            const raw = getValue('lastfm_daily_call_limit', '50000');
            const parsed = parseInt(raw, 10);
            return Number.isFinite(parsed) && parsed >= 0 ? parsed : 50000;
          })()
        }
      ),
      filesystem: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.filesystem) || {},
        {
          audio_formats: getValue('filesystem_audio_formats', '.mp3, .flac, .m4a, .ogg, .wav, .aac, .wma')
            .split(',')
            .map((ext) => ext.trim())
            .filter(Boolean)
        }
      ),
      playlists: {
        essential_playlists_enabled: getChecked('playlists_essential_enabled', true),
        essential_include_featured: getChecked('playlists_essential_include_featured', true),
        essential_name_template: getValue('playlists_essential_name_template', '{artist} - Essential Collection'),
        genre_playlists_enabled: getChecked('playlists_genre_playlists_enabled', true),
        new_music_playlist_enabled: getChecked('playlists_new_music_enabled', true),
        genre_playlists_delete_enabled: getChecked('playlists_genre_delete_enabled', true),
        genre_playlists_create_threshold: parseInt(getValue('playlists_genre_create_threshold', '100'), 10) || 100,
        genre_playlists_delete_threshold: parseInt(getValue('playlists_genre_delete_threshold', '80'), 10) || 80,
        genre_playlists_min_stars: parseInt(getValue('playlists_genre_min_stars', '4'), 10) || 4,
        // ⭐ Also pool each track into its BASE genre (Metalcore -> Metal). Leaf
        // playlists are kept. Default ON, matching the backend getter.
        genre_playlists_parent_rollups: getChecked('playlists_genre_parent_rollups', true),
        genre_playlists_max_genres: parseInt(getValue('playlists_genre_max_genres', '3'), 10) || 3,
      // ⚠️ 0 means "no cap", so a `|| 300` guard would make it impossible to
      // express — mirror the max_per_artist collector below.
      genre_playlists_max_tracks: (() => {
        const raw = parseInt(getValue('playlists_genre_max_tracks', '300'), 10);
        return Number.isFinite(raw) && raw >= 0 ? raw : 300;
      })(),
      //: Cap on one artist's Essential Collection.
      essential_max_tracks: (() => {
        const raw = parseInt(getValue('playlists_essential_max_tracks', '50'), 10);
        return Number.isFinite(raw) && raw > 0 ? raw : 50;
      })(),
      // ── Essential VOCALIST collections (cross-project) ────────────────
      essential_vocalists_enabled: getChecked('playlists_essential_vocalists_enabled', true),
      essential_vocalists_include_featured: getChecked('playlists_essential_vocalists_include_featured', true),
      essential_vocalists_name_template: getValue('playlists_essential_vocalists_name_template', '{artist} - Essential Vocalist Collection') || '{artist} - Essential Vocalist Collection',
      essential_vocalists_min_tracks: parseInt(getValue('playlists_essential_vocalists_min_tracks', '15'), 10) || 15,
      essential_vocalists_min_release_groups: parseInt(getValue('playlists_essential_vocalists_min_release_groups', '4'), 10) || 4,
      essential_vocalists_min_projects_with_five: parseInt(getValue('playlists_essential_vocalists_min_projects_with_five', '2'), 10) || 2,
      essential_vocalists_min_project_tracks: parseInt(getValue('playlists_essential_vocalists_min_project_tracks', '5'), 10) || 5,
      essential_vocalists_min_projects: parseInt(getValue('playlists_essential_vocalists_min_projects', '3'), 10) || 3,
      essential_vocalists_min_outside_dominant: parseInt(getValue('playlists_essential_vocalists_min_outside_dominant', '5'), 10) || 5,
      essential_vocalists_min_outside_ratio: (() => {
        const raw = parseFloat(getValue('playlists_essential_vocalists_min_outside_ratio', '0.25'));
        return Number.isFinite(raw) ? Math.max(0, Math.min(1, raw)) : 0.25;
      })(),
      essential_vocalists_max_tracks: parseInt(getValue('playlists_essential_vocalists_max_tracks', '50'), 10) || 50,
      // ⚠️ THE EIGHT OPTIONAL PLAYLIST FAMILIES.
      //
      // These were absent from this collector while the BACKEND read every one
      // of them, and ``save_config`` replaces the whole ``playlists`` section
      // (only top-level sections are carried forward). So any save from this
      // page DELETED all of these keys, resetting every family to its code
      // default — the toggles appeared to do nothing because the value was
      // never written. Every id below must exist in
      // ``test_site/templates/Pages/config.html``; a collector with no input
      // reads its default and force-writes that instead.
      decade_playlists_enabled: getChecked('playlists_decade_enabled', false),
      decade_playlists_name_template: getValue('playlists_decade_name_template', '{decade}s - Top Tracks') || '{decade}s - Top Tracks',
      decade_playlists_min_tracks: parseInt(getValue('playlists_decade_min_tracks', '50'), 10) || 50,
      decade_playlists_max_tracks: parseInt(getValue('playlists_decade_max_tracks', '200'), 10) || 200,
      hit_singles_playlist_enabled: getChecked('playlists_hit_singles_enabled', false),
      hit_singles_playlist_name: getValue('playlists_hit_singles_name', 'Hit Singles') || 'Hit Singles',
      hit_singles_max_tracks: parseInt(getValue('playlists_hit_singles_max_tracks', '250'), 10) || 250,
      hidden_gems_playlist_enabled: getChecked('playlists_hidden_gems_enabled', false),
      hidden_gems_playlist_name: getValue('playlists_hidden_gems_name', 'Hidden Gems') || 'Hidden Gems',
      hidden_gems_max_tracks: parseInt(getValue('playlists_hidden_gems_max_tracks', '200'), 10) || 200,
      new_releases_playlist_enabled: getChecked('playlists_new_releases_enabled', false),
      new_releases_playlist_name: getValue('playlists_new_releases_name', 'New Releases') || 'New Releases',
      new_releases_max_tracks: parseInt(getValue('playlists_new_releases_max_tracks', '100'), 10) || 100,
      covers_playlist_enabled: getChecked('playlists_covers_enabled', false),
      covers_playlist_name: getValue('playlists_covers_name', 'Great Covers') || 'Great Covers',
      covers_max_tracks: parseInt(getValue('playlists_covers_max_tracks', '150'), 10) || 150,
      // The star floor a cover must reach to be considered at all. 0 disables it.
      covers_min_stars: parseInt(getValue('playlists_covers_min_stars', '4'), 10),
      // Per-genre Great Covers. Off leaves the single library-wide playlist
      // above as the only one; on adds one playlist per selected main genre.
      covers_genre_playlists_enabled: getChecked('playlists_covers_genre_enabled', false),
      covers_genre_playlists_name_template: getValue('playlists_covers_genre_name_template', '{genre} - Great Covers') || '{genre} - Great Covers',
      covers_genre_playlists_min_tracks: parseInt(getValue('playlists_covers_genre_min_tracks', '12'), 10) || 12,
      covers_genre_playlists_max_tracks: parseInt(getValue('playlists_covers_genre_max_tracks', '100'), 10) || 100,
      // The checkboxes are rendered from the vocabulary's ROOT genres only, so
      // this list can never carry a subgenre. An empty selection is a real
      // choice (split on, no genre playlists) and stays [].
      covers_genre_playlists_genres: Array.from(
        document.querySelectorAll('.playlist-cover-genre:checked')
      ).map((el) => el.value).filter(Boolean),
      acoustic_playlist_enabled: getChecked('playlists_acoustic_enabled', false),
      acoustic_playlist_name: getValue('playlists_acoustic_name', 'Acoustic Essentials') || 'Acoustic Essentials',
      acoustic_max_tracks: parseInt(getValue('playlists_acoustic_max_tracks', '150'), 10) || 150,
      high_energy_playlist_enabled: getChecked('playlists_high_energy_enabled', false),
      high_energy_playlist_name: getValue('playlists_high_energy_name', 'High Energy & Upbeat') || 'High Energy & Upbeat',
      high_energy_max_tracks: parseInt(getValue('playlists_high_energy_max_tracks', '200'), 10) || 200,
      mood_playlists_enabled: getChecked('playlists_mood_enabled', false),
      mood_playlists_name_template: getValue('playlists_mood_name_template', '{mood} - Mix') || '{mood} - Mix',
      mood_playlists_min_tracks: parseInt(getValue('playlists_mood_min_tracks', '40'), 10) || 40,
      mood_playlists_max_tracks: parseInt(getValue('playlists_mood_max_tracks', '150'), 10) || 150,
      // Per-user favourite playlists (Favourite Artists / Favourite Albums).
      favourite_playlists_enabled: getChecked('playlists_favourite_enabled', true),
      favourite_min_stars: parseInt(getValue('playlists_favourite_min_stars', '4'), 10) || 4,
      favourite_artists_name: getValue('playlists_favourite_artists_name', 'Favourite Artists') || 'Favourite Artists',
      favourite_albums_name: getValue('playlists_favourite_albums_name', 'Favourite Albums') || 'Favourite Albums',
      sync_favourites_from_navidrome: getChecked('playlists_favourite_sync', false),
      // AI cover art for the Top Genre playlists (Gemini). Key lives in
      // api_integrations.gemini below.
      genre_playlist_ai_cover_enabled: getChecked('playlists_genre_ai_cover_enabled', true),
      genre_playlist_ai_cover_regenerate: getChecked('playlists_genre_ai_cover_regenerate', false),
      genre_playlist_ai_cover_prompt: getValue('playlists_genre_ai_cover_prompt', ''),
      playlist_order_mode: getValue('playlists_order_mode', 'final_score') || 'final_score',
      // ⚠️ Math.max(0, raw), NOT `|| 4`: 0 means "no per-artist cap", so a
      // `|| default` guard would make that impossible to express.
      //
      // ⚠️ THE FALLBACK IS 4, NOT 25. It read '25' while the template, the
      // Python resolver and the help text all said 4. A config that predates
      // the key therefore loaded as 25 in this page and — on any save — wrote
      // 25 BACK, which is the reported "the artist cap still looks like five
      // rather than three or four": the effective cap was whatever a stale
      // value happened to be, not the documented default.
      genre_playlists_max_per_artist: (() => {
        const raw = parseInt(getValue('playlists_max_per_artist', '4'), 10);
        return Number.isFinite(raw) ? Math.max(0, raw) : 4;
      })(),
      playlist_interleave_artists: getChecked('playlists_interleave_artists', true),
      // Reorders a finished playlist once per ISO week. Applied AFTER the cap,
      // so membership never changes — only the sequence.
      weekly_shuffle_enabled: getChecked('playlists_weekly_shuffle', true),
      // Which playlist FAMILIES rotate. A top-tracks chart is a shopping list
      // and rotates; an Essential collection is a ranked best-of and does not,
      // because "track 1 is their strongest" is the only thing it says.
      weekly_shuffle_genre_top_tracks: getChecked('playlists_shuffle_genre', true),
      weekly_shuffle_new_music: getChecked('playlists_shuffle_new_music', true),
      weekly_shuffle_essential: getChecked('playlists_shuffle_essential', false),
      // genre_exclusions was REMOVED — playlists pool purely from Final
      // Genres now, which are already mutually exclusive per track.
        exclude_christmas_from_playlists: getChecked('playlists_exclude_christmas', true),
        christmas_playlist_marker: getValue('playlists_christmas_marker', 'christmas') || 'christmas',
        genre_playlists_name_template: getValue('playlists_genre_name_template', '{genre} - Top Tracks'),
        excluded_artists: [...configExcludedArtists],
      },
      navidrome: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.navidrome) || {},
        {
          auto_public_playlists: getChecked('api_navidrome_auto_public_playlists', false),
          playlist_cover_art: getChecked('api_navidrome_playlist_cover_art', false)
        }
      ),
      // Safe shutdown for database maintenance. The auto-resume value exists so a
      // forgotten shutdown cannot leave the app dormant forever. Merged over
      // pageConfig at BOTH levels so un-rendered sibling keys survive.
      maintenance: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.maintenance) || {},
        {
          safe_shutdown: Object.assign(
            {},
            ((global.pageConfig && global.pageConfig.maintenance
              && global.pageConfig.maintenance.safe_shutdown) || {}),
            {
              enabled: getChecked('safe_shutdown_enabled', true),
              drain_timeout_seconds: parseInt(getValue('safe_shutdown_drain_timeout', '60')) || 0,
              auto_cancel_after_minutes: parseInt(getValue('safe_shutdown_auto_cancel', '120')) || 0,
              release_connections: getChecked('safe_shutdown_release_connections', true)
            }
          )
        }
      ),
      // Large album saves: past this track count the file-tagging half runs in a
      // background service, so the response is not held past Cloudflare's 100s
      // origin timeout (the reported 524).
      album_save: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.album_save) || {},
        {
          background: Object.assign(
            {},
            ((global.pageConfig && global.pageConfig.album_save
              && global.pageConfig.album_save.background) || {}),
            {
              enabled: getChecked('album_save_background_enabled', true),
              track_threshold: parseInt(getValue('album_save_background_threshold', '40')) || 0
            }
          )
        }
      ),
      // ⚠️ MERGED over pageConfig at the section AND nested-block level.
      // ``downloads.matching`` (min_accept_score / top_n_candidates /
      // early_accept_length_tolerance) is read by the backend but not rendered
      // here — a bare literal deleted it on every save.
      downloads: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.downloads) || {},
        {
        folder: getValue('downloads_folder'),
        external_export_path: getValue('external_export_path'),
        file_name_format: getValue('downloads_file_name_format', '{album_artist}/{year} - {album}/{track_number}. {artist} - {title}'),
        quality_filter: (() => {
          const priorities = [];
          if (getChecked('downloads_quality_allow_mp3_320', true)) priorities.push({ format: 'mp3', bitrate_kbps: 320 });
          if (getChecked('downloads_quality_allow_flac', true)) priorities.push({ format: 'flac', bitrate_kbps: null });
          return Object.assign(
            {},
            ((global.pageConfig && global.pageConfig.downloads
              && global.pageConfig.downloads.quality_filter) || {}),
            {
              enabled: getChecked('downloads_quality_enabled'),
              reject_others: getChecked('downloads_quality_reject_others', true),
              bitrate_tolerance: parseInt(getValue('downloads_quality_bitrate_tolerance', '5')) || 5,
              priorities: priorities
            }
          );
        })(),
        // Re-align imported downloads with the release their queue row names.
        // The `limit` is a cap on QUEUE ROWS examined per run: each release needs
        // a MusicBrainz lookup and that client is rate-limited, so an unbounded
        // first run would crawl. 0 = no cap.
        metadata_heal: Object.assign(
          {},
          ((global.pageConfig && global.pageConfig.downloads
            && global.pageConfig.downloads.metadata_heal) || {}),
          {
            enabled: getChecked('downloads_heal_enabled'),
            run_on_startup: getChecked('downloads_heal_on_startup', true),
            limit: parseInt(getValue('downloads_heal_limit', '200')) || 0
          }
        ),
        // Soulseek search quality: bitrate floor for the first pass + optional
        // low-quality fallback tier (rare releases only exist as 128kbps MP3s).
        quality: Object.assign(
          {},
          (global.pageConfig && global.pageConfig.downloads && global.pageConfig.downloads.quality) || {},
          {
            min_bitrate: parseInt(getValue('downloads_search_min_bitrate', '192')) || 192,
            min_sample_rate: parseInt(getValue('downloads_search_min_sample_rate', '44100')) || 44100,
            min_length_seconds: parseInt(getValue('downloads_search_min_length', '30')) || 30,
            allow_low_quality_fallback: getChecked('downloads_search_quality_fallback'),
            fallback_min_bitrate: parseInt(getValue('downloads_search_fallback_bitrate', '128')) || 128,
            // Container types a download may be accepted in. Only these are
            // offered as matches; anything else is rejected from the queue.
            // An empty array disables the check (accept any type).
            allowed_formats: Array.from(
              document.querySelectorAll('.download-format-check:checked')
            ).map((el) => el.value)
          }
        ),
        conversion: Object.assign(
          {},
          ((global.pageConfig && global.pageConfig.downloads
            && global.pageConfig.downloads.conversion) || {}),
          {
            enabled: getChecked('downloads_conversion_enabled'),
            mode: getValue('downloads_conversion_mode', 'flac_to_mp3'),
            mp3_bitrate_kbps: parseInt(getValue('downloads_conversion_mp3_bitrate', '320')) || 320,
            original_handling: getValue('downloads_conversion_original_handling', 'move_to_original'),
            original_subfolder: getValue('downloads_conversion_original_subfolder', 'Original')
          }
        )
        }
      ),
      // Merged over pageConfig: `watcher.navidrome_sync_wait` and any other
      // un-rendered key would otherwise be deleted on every save.
      watcher: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.watcher) || {},
        {
          scan_interval: parseInt(getValue('watcher_scan_interval', '30')) || 30,
          auto_import_enabled: getChecked('watcher_auto_import', true),
          auto_popularity_scan: getChecked('watcher_auto_popularity', true),
          downloads_watcher_enabled: getChecked('watcher_downloads_enabled', true)
        }
      ),
      // Scheduled background jobs (APScheduler).  This section MUST be in the
      // payload: save_config() REPLACES config.yaml wholesale, so a payload
      // without `scheduler:` deletes every interval and the timezone on the
      // next save — which is exactly what used to happen, silently resetting
      // the scheduled library sync / popularity scan to their defaults.
      // Everything this page does not collect is carried across untouched.
      scheduler: Object.assign(
        {},
        _sched,
        {
          jobs: Object.assign(
            {},
            _schedJobs,
            {
              library_sync: Object.assign(
                {},
                _schedJobs.library_sync || {},
                // 0 is legal ("never run on a schedule"), so parseNumber and
                // NOT `|| 360`.
                { interval_minutes: parseNumber('scheduler_library_sync_interval_minutes', 360) }
              ),
              popularity_scan: Object.assign(
                {},
                _schedJobs.popularity_scan || {},
                { interval_minutes: parseNumber('scheduler_popularity_scan_interval_minutes', 1440) }
              ),
              navidrome_import: Object.assign(
                {},
                _schedJobs.navidrome_import || {},
                // 0 is legal ("never import on a schedule"), so parseNumber and
                // NOT `|| 240` — that would turn "off" back into "every 4h".
                { interval_minutes: parseNumber('scheduler_navidrome_import_interval_minutes', 240) }
              )
            }
          )
        }
      ),
      features: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.features) || {},
        {
          retry_scheduler: {
            interval_seconds: parseInt(getValue('retry_scheduler_interval', '60')) || 60,
            auto_start: getChecked('retry_scheduler_enabled', true)
          },
          download_queue_cleanup_scheduler: {
            enabled: getChecked('queue_cleanup_scheduler_enabled', true),
            interval_minutes: parseInt(getValue('queue_cleanup_scheduler_interval_minutes', '60')) || 60
          },
          downloads_duplicate_cleanup: {
            delete_duplicate_files: getChecked('downloads_delete_duplicate_files', true),
            prune_empty_folders: getChecked('downloads_prune_empty_folders', true)
          },
          mature_track_min_age_years: parseInt(getValue('mature_track_min_age_years', '2')) || 2,
          // How many abandoned artists may still be winding down before the
          // full scan waits for them. 0 = never wait, so it is NOT guarded
          // with `|| 1` (that would turn "never wait" back into "wait for 1").
          full_scan_max_abandoned_workers: (() => {
            const raw = parseInt(getValue('pop_max_abandoned_workers', '1'), 10);
            return Number.isFinite(raw) ? Math.max(0, raw) : 1;
          })(),
          daily_musicbrainz_release_scan_enabled: getChecked('daily_musicbrainz_release_scan_enabled', true),
          daily_musicbrainz_release_lookback_days: parseInt(getValue('daily_musicbrainz_release_lookback_days', '42')) || 42,
          daily_musicbrainz_release_lookahead_days: parseInt(getValue('daily_musicbrainz_release_lookahead_days', '120')) || 120,
          daily_musicbrainz_release_max_artists: parseInt(getValue('daily_musicbrainz_release_max_artists', '5000')) || 5000,
          daily_musicbrainz_release_per_artist_limit: parseInt(getValue('daily_musicbrainz_release_per_artist_limit', '100')) || 100,
          daily_musicbrainz_release_global_limit: parseInt(getValue('daily_musicbrainz_release_global_limit', '50')) || 0,
          upcoming_releases_scan_enabled: getChecked('upcoming_releases_scan_enabled', true),
          upcoming_releases_purge_days: parseInt(getValue('upcoming_releases_purge_days', '30')) || 30,
          // parseNumber, NOT `parseInt(...) || 28`: 0 is a legitimate value here
          // ("show nothing older / nothing future-dated") and `||` would replace
          // it with the default. parseNumber only falls back on NaN.
          upcoming_releases_lookback_days: parseNumber('upcoming_releases_lookback_days', 28),
          upcoming_releases_lookahead_days: parseNumber('upcoming_releases_lookahead_days', 14)
        },
        collectFeatureFieldOverrides()
      ),
      single_detection: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.single_detection) || {},
        {
          zscore_high_threshold: parseFloat(getValue('zscore_high_threshold', '1.0')) || 1.0,
          zscore_medium_threshold: parseFloat(getValue('zscore_medium_threshold', '0.6')) || 0.6,
          star_epsilon_score_points: parseFloat(getValue('star_epsilon_score_points', '0.5')) || 0.5,
          artist_top_percentile: parseFloat(getValue('sd_artist_pct', '0.10')) || 0.10,
          artist_top_percentile_large: parseFloat(getValue('sd_artist_pct_large', '0.25')) || 0.25,
          artist_catalog_large_threshold: parseInt(getValue('sd_artist_pct_large_threshold', '30'), 10) || 30,
          artist_medium_bump_percentile: parseFloat(getValue('sd_artist_medium_pct', '0.20')) || 0.20,
          artist_top_percentile_force_5_star: parseFloat(getValue('sd_force_5star_pct', '0.03')) || 0,
          artist_top_percentile_force_4_star: parseFloat(getValue('sd_force_4star_pct', '0.10')) || 0,
          listener_5star_z_threshold: parseFloat(getValue('listener_5star_z_threshold', '1.0')) || 1.0,
          always_check_discogs_video: getChecked('always_check_discogs_video', false),
          single_boost: parseFloat(getValue('single_boost', '1.15')) || 1.15,
          metadata_score_floor: parseFloat(getValue('metadata_score_floor', '5.0')) || 5.0,
          live_weight_penalty: parseFloat(getValue('live_weight_penalty', '0.5')) || 0.5,
          instrumental_weight_penalty: parseFloat(getValue('instrumental_weight_penalty', '0.8')) || 0.8,
          live_4star_requires_single: getChecked('live_4star_requires_single', true),
          single_organic_floor_score: parseFloat(getValue('single_organic_floor_score', '45.0')) || 45.0,
          single_organic_floor_listeners: parseFloat(getValue('single_organic_floor_listeners', '1000')) || 1000,
          log_ratio_enabled: getChecked('log_ratio_enabled', true),
          log_ratio_divergence_threshold: parseFloat(getValue('log_ratio_divergence_threshold', '0.85')) || 0.85,
          log_ratio_reject_lf_min_lb: parseInt(getValue('log_ratio_reject_lf_min_lb', '50'), 10) || 50,
          log_ratio_reject_lb_min_lf: parseInt(getValue('log_ratio_reject_lb_min_lf', '100'), 10) || 100,
          interlude_lb_outlier_enabled: getChecked('interlude_lb_outlier_enabled', true),
          interlude_lb_max_duration_s: parseInt(getValue('interlude_lb_max_duration_s', '180'), 10) || 180,
          interlude_lb_ratio_factor: parseFloat(getValue('interlude_lb_ratio_factor', '3.0')) || 3.0,
          interlude_lb_min_count: parseInt(getValue('interlude_lb_min_count', '500'), 10) || 500,
          // Various Artists compilation guard. Without these two the checkboxes
          // would appear to save and then silently revert on reload — the same
          // class of bug as every other field omitted from this object.
          compilation_tracklist_guard: getChecked('compilation_tracklist_guard', true),
          compilation_tracklist_floor: parseFloat(getValue('compilation_tracklist_floor', '0.6')) || 0.6,
          star_5: {
            album_z: parseNumber('star5_album_z', 1.0),
            artist_z: parseNumber('star5_artist_z', 1.2)
          },
          star_4: {
            album_z: parseNumber('star4_album_z', 0.5),
            artist_z: parseNumber('star4_artist_z', 1.0)
          },
          star_3: {
            album_z: parseNumber('star3_album_z', -0.5)
          },
          star_2: {
            album_z: parseNumber('star2_album_z', -1.2)
          },
          album_scaling: {
            peak_catalog_top_pct: parseFloat(getValue('era_peak_catalog_top_pct', '0.20')) || 0.20,
            peak_album_top_n: parseInt(getValue('era_peak_album_top_n', '3')) || 3,
            peak_max_5star_slots: parseInt(getValue('era_peak_max_5star_slots', '4')) || 4,
            solid_catalog_top_pct: parseFloat(getValue('era_solid_catalog_top_pct', '0.15')) || 0.15,
            solid_album_top_n: parseInt(getValue('era_solid_album_top_n', '3')) || 3,
            solid_max_5star_slots: parseInt(getValue('era_solid_max_5star_slots', '3')) || 3,
            minor_catalog_top_pct: parseFloat(getValue('era_minor_catalog_top_pct', '0.10')) || 0.10,
            minor_album_top_n: parseInt(getValue('era_minor_album_top_n', '3')) || 3,
            minor_max_5star_slots: parseInt(getValue('era_minor_max_5star_slots', '2')) || 2,
            peak_era_min_ratio: parseFloat(getValue('peak_era_min_ratio', '0.75')) || 0.75,
            solid_era_min_ratio: parseFloat(getValue('solid_era_min_ratio', '0.40')) || 0.40,
            penalty_min_age_years: parseNumber('album_penalty_min_age_years', 2),
            penalty_min_catalogue_albums: parseNumber('album_penalty_min_catalogue_albums', 3),
            penalty_min_catalogue_tracks: parseNumber('album_penalty_min_catalogue_tracks', 30),
            penalty_minor_max_5star_slots: parseNumber('album_penalty_minor_max_5star_slots', 1),
            penalty_minor_max_4star_slots: parseNumber('album_penalty_minor_max_4star_slots', 2)
          },
          // The album RATIO standout gate — the "shape of popularity" 5★ test.
          // Every field must be listed or it saves, appears to work, then
          // silently reverts on reload (the same bug class as omitting a field
          // from any other payload object here).
          album_ratio_standout: {
            enabled: getChecked('album_ratio_standout_enabled', true),
            runner_up_min: parseFloat(getValue('album_ratio_runner_up_min', '1.5')) || 1.5,
            median_min: parseFloat(getValue('album_ratio_median_min', '3.0')) || 3.0,
            floor_min: parseFloat(getValue('album_ratio_floor_min', '10.0')) || 10.0,
            min_passed: parseInt(getValue('album_ratio_min_passed', '3'), 10) || 3,
            live_runner_up_min: parseFloat(getValue('album_ratio_live_runner_up_min', '1.5')) || 1.5,
            live_median_min: parseFloat(getValue('album_ratio_live_median_min', '2.0')) || 2.0,
            live_floor_min: parseFloat(getValue('album_ratio_live_floor_min', '5.0')) || 5.0,
            live_min_passed: parseInt(getValue('album_ratio_live_min_passed', '2'), 10) || 2
          },
          // Compilation rating against the artist's ONLINE catalogue. Used only
          // when the local library is too thin to rank a credited artist's
          // tracks (the soundtrack / Various Artists case), where an artist's
          // global #1 otherwise cannot be told apart from filler.
          compilation_online_catalogue: {
            enabled: getChecked('compilation_online_catalogue_enabled', true),
            min_local_catalogue: parseInt(getValue('compilation_online_min_local_catalogue', '5'), 10) || 5,
            min_catalogue_size: parseInt(getValue('compilation_online_min_catalogue_size', '5'), 10) || 5,
            rank_percentile_5star: parseFloat(getValue('compilation_online_rank_percentile_5star', '0.02')) || 0.02,
            rank_percentile_4star: parseFloat(getValue('compilation_online_rank_percentile_4star', '0.10')) || 0.10,
            rank_percentile_3star: parseFloat(getValue('compilation_online_rank_percentile_3star', '0.35')) || 0.35,
            rank_percentile_2star: parseFloat(getValue('compilation_online_rank_percentile_2star', '0.65')) || 0.65,
            // The two absolute guards. Read with an explicit finite check
            // rather than ``|| default``: 0 is a MEANINGFUL value here (it
            // disables the guard), and ``0 || 55`` would silently restore the
            // default the user just turned off.
            top_tier_min_score: (function () { var v = parseFloat(getValue('compilation_online_top_tier_min_score', '55')); return isFinite(v) ? v : 55; })(),
            top_tier_min_listeners: (function () { var v = parseInt(getValue('compilation_online_top_tier_min_listeners', '250000'), 10); return isFinite(v) ? v : 250000; })(),
            high_tier_min_score: (function () { var v = parseFloat(getValue('compilation_online_high_tier_min_score', '45')); return isFinite(v) ? v : 45; })(),
            high_tier_min_listeners: (function () { var v = parseInt(getValue('compilation_online_high_tier_min_listeners', '1000'), 10); return isFinite(v) ? v : 1000; })(),
            standout_floor_percentile: (function () { var v = parseFloat(getValue('compilation_online_standout_floor_percentile', '0.10')); return isFinite(v) ? v : 0.10; })(),
            standout_floor_stars: (function () { var v = parseInt(getValue('compilation_online_standout_floor_stars', '4'), 10); return isFinite(v) ? v : 4; })()
          },
          album_star_curve: {
            enabled: getChecked('album_star_curve_enabled', false),
            curve_5star_percentile: (function () { var v = parseFloat(getValue('album_star_curve_curve_5star_percentile', '0.85')); return isFinite(v) ? v : 0.85; })(),
            curve_4star_percentile: (function () { var v = parseFloat(getValue('album_star_curve_curve_4star_percentile', '0.65')); return isFinite(v) ? v : 0.65; })(),
            curve_3star_percentile: (function () { var v = parseFloat(getValue('album_star_curve_curve_3star_percentile', '0.35')); return isFinite(v) ? v : 0.35; })(),
            curve_2star_percentile: (function () { var v = parseFloat(getValue('album_star_curve_curve_2star_percentile', '0.12')); return isFinite(v) ? v : 0.12; })(),
            catalogue_cap_5star: (function () { var v = parseFloat(getValue('album_star_curve_catalogue_cap_5star', '0.85')); return isFinite(v) ? v : 0.85; })(),
            catalogue_cap_4star: (function () { var v = parseFloat(getValue('album_star_curve_catalogue_cap_4star', '0.60')); return isFinite(v) ? v : 0.60; })(),
            catalogue_cap_3star: (function () { var v = parseFloat(getValue('album_star_curve_catalogue_cap_3star', '0.30')); return isFinite(v) ? v : 0.30; })(),
            catalogue_cap_2star: (function () { var v = parseFloat(getValue('album_star_curve_catalogue_cap_2star', '0.10')); return isFinite(v) ? v : 0.10; })(),
            five_star_min_listeners: (function () { var v = parseInt(getValue('album_star_curve_five_star_min_listeners', '0'), 10); return isFinite(v) ? v : 0; })(),
            min_album_tracks: (function () { var v = parseInt(getValue('album_star_curve_min_album_tracks', '3'), 10); return isFinite(v) ? v : 3; })()
          },
          // Live-album rating model. Merged over pageConfig so the sub-block
          // survives even when the UI is older than the config file.
          live_album_scaling: Object.assign(
            {},
            ((global.pageConfig && global.pageConfig.single_detection
              && global.pageConfig.single_detection.live_album_scaling) || {}),
            {
              enabled: getChecked('live_album_scaling_enabled', true),
              mode: getValue('live_album_scaling_mode', 'artist_and_album') || 'artist_and_album',
              max_stars: (function () { var v = parseInt(getValue('live_album_scaling_max_stars', '3'), 10); return isFinite(v) ? v : 3; })(),
              artist_z_star5: (function () { var v = parseFloat(getValue('live_album_scaling_artist_z_star5', '1.50')); return isFinite(v) ? v : 1.50; })(),
              artist_z_star4: (function () { var v = parseFloat(getValue('live_album_scaling_artist_z_star4', '1.00')); return isFinite(v) ? v : 1.00; })(),
              artist_z_star3: (function () { var v = parseFloat(getValue('live_album_scaling_artist_z_star3', '-0.25')); return isFinite(v) ? v : -0.25; })(),
              artist_z_star2: (function () { var v = parseFloat(getValue('live_album_scaling_artist_z_star2', '-1.20')); return isFinite(v) ? v : -1.20; })(),
              album_z_gate: (function () { var v = parseFloat(getValue('live_album_scaling_album_z_gate', '2.00')); return isFinite(v) ? v : 2.00; })(),
              promote_artist_z_min: (function () { var v = parseFloat(getValue('live_album_scaling_promote_artist_z_min', '0.50')); return isFinite(v) ? v : 0.50; })(),
              min_catalogue: (function () { var v = parseInt(getValue('live_album_scaling_min_catalogue', '8'), 10); return isFinite(v) ? v : 8; })(),
              max_5star_slots: (function () { var v = parseInt(getValue('live_album_scaling_max_5star_slots', '1'), 10); return isFinite(v) ? v : 1; })(),
              max_4star_slots: (function () { var v = parseInt(getValue('live_album_scaling_max_4star_slots', '2'), 10); return isFinite(v) ? v : 2; })(),
              track_fraction: (function () { var v = parseFloat(getValue('live_album_scaling_track_fraction', '0.60')); return isFinite(v) ? v : 0.60; })()
            }
          ),
          star_resync: {
            enabled: getChecked('star_resync_enabled', true),
            write_file_tags: getChecked('star_resync_write_file_tags', true) ? 1 : 0,
            sync_navidrome: getChecked('star_resync_sync_navidrome', true) ? 1 : 0,
            albums_per_batch: (function () { var v = parseInt(getValue('star_resync_albums_per_batch', '25'), 10); return isFinite(v) && v > 0 ? v : 25; })()
          },
          // ⚠️ Read by ``get_compilation_ladder_config`` (helpers/config_helpers.py).
          // The six inputs render in this tree, but without this block the value
          // never reached the payload and every save left the stored ladder
          // untouched (or reset it). Kept identical to static/js/config.js.
          compilation_ladder: {
            enabled: getChecked('compilation_ladder_enabled', false) ? 1 : 0,
            catalogue_is_cap_only: getChecked('compilation_ladder_catalogue_is_cap_only', true) ? 1 : 0,
            five_star_listeners: (function () { var v = parseFloat(getValue('compilation_ladder_five_star_listeners', '900000')); return isFinite(v) ? v : 900000; })(),
            four_star_listeners: (function () { var v = parseFloat(getValue('compilation_ladder_four_star_listeners', '120000')); return isFinite(v) ? v : 120000; })(),
            three_star_listeners: (function () { var v = parseFloat(getValue('compilation_ladder_three_star_listeners', '15000')); return isFinite(v) ? v : 15000; })(),
            two_star_listeners: (function () { var v = parseFloat(getValue('compilation_ladder_two_star_listeners', '2000')); return isFinite(v) ? v : 2000; })()
          }
        }
      ),
      metadata_update: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.metadata_update) || {},
        {
          album_name_source: getValue('metadata_update_album_name_source', 'dedupe'),
          album_name_update_target: getValue('metadata_update_album_name_target', 'db'),
          apply_during_scan: getValue('metadata_update_apply_during_scan', 'true') !== 'false',
          album_mbid_guard: Object.assign(
            {},
            ((global.pageConfig && global.pageConfig.metadata_update && global.pageConfig.metadata_update.album_mbid_guard) || {}),
            {
              enabled: getValue('metadata_update_mbid_guard_enabled', 'true') !== 'false',
              min_similarity: parseFloat(getValue('metadata_update_mbid_guard_min_similarity', '0.65')) || 0.65,
              allow_disc_folders: getValue('metadata_update_mbid_guard_allow_disc_folders', 'true') !== 'false'
            }
          ),
          update_on_files: Object.assign(
            {},
            ((global.pageConfig && global.pageConfig.metadata_update && global.pageConfig.metadata_update.update_on_files) || {}),
            {
              album_name: getChecked('metadata_update_field_album_name', false),
              year: getChecked('metadata_update_field_year', false),
              album_artist: getChecked('metadata_update_field_album_artist', false),
              genres: getChecked('metadata_update_field_genres', false),
              cover_art: getChecked('metadata_update_field_cover_art', false),
              lyrics: getChecked('metadata_update_field_lyrics', false)
            }
          )
        }
      ),
      popularity: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.popularity) || {},
        {
          weights: {
            lastfm: parseFloat(getValue('pop_weight_lastfm', '0.55')) || 0.55,
            listenbrainz: parseFloat(getValue('pop_weight_listenbrainz', '0.35')) || 0.35,
            age: parseFloat(getValue('pop_weight_age', '0.10')) || 0.10
          },
          // THE single scan-timeout knob: the per-album and per-artist
          // budgets are derived from it (track_timeout * track count, plus
          // fixed overhead for the artist). 0 DISABLES the whole safety net,
          // so this is NOT guarded with `|| 30` — that would turn the
          // "disabled" value back into the default.
          track_timeout_seconds: (() => {
            const raw = parseInt(getValue('pop_track_timeout_seconds', '30'), 10);
            return Number.isFinite(raw) ? Math.max(0, raw) : 30;
          })(),
          scan_threads: parseInt(getValue('pop_scan_threads', '4'), 10) || 4,
          prefetch_budget_seconds: parseInt(getValue('pop_prefetch_budget_seconds', '360'), 10) || 360,
          // ⚠️ Read by ``get_velocity_scoring_config`` (popularity_config.py).
          // Emitted here so the opt-in velocity / collision terms are reachable
          // from this tree, identical to static/js/config.js. Off by default.
          velocity: {
            enabled: getChecked('pop_velocity_enabled', false),
            weight: (function () { var v = parseFloat(getValue('pop_velocity_weight', '0.0')); return isFinite(v) ? Math.max(0, Math.min(1, v)) : 0.0; })(),
            collision_damping: (function () { var v = parseFloat(getValue('pop_velocity_collision_damping', '0.88')); return isFinite(v) ? Math.max(0, Math.min(1, v)) : 0.88; })(),
            collision_min_listens: (function () { var v = parseInt(getValue('pop_velocity_collision_min_listens', '50000'), 10); return isFinite(v) ? Math.max(0, v) : 50000; })()
          }
        }
      ),
      // Library-search behaviour. Merged over pageConfig so the sibling
      // ``search.strip_keywords`` (written by the Search Filters card) survives —
      // ``save_config`` writes this section verbatim.
      search: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.search) || {},
        {
          fuzzy: Object.assign(
            {},
            ((global.pageConfig && global.pageConfig.search && global.pageConfig.search.fuzzy) || {}),
            { enabled: getChecked('search_fuzzy_enabled', true) }
          )
        }
      ),
      statistics: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.statistics) || {},
        {
          exclude_from_median_below_seconds: parseFloat(getValue('statistics_exclude_below_seconds', '60')) || 0,
          short_track_star_cap: {
            enabled: getChecked('short_track_star_cap_enabled', true),
            max_duration_seconds: parseFloat(getValue('short_track_star_cap_max_duration_seconds', '70')) || 0,
            max_stars: parseInt(getValue('short_track_star_cap_max_stars', '2'), 10) || 2
          }
        }
      ),
      filters: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.filters) || {},
        {
          exclude_title_regex: getValue('statistics_exclude_title_regex', '')
        }
      ),
      tagging: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.tagging) || {},
        {
          write_tags_to_file: getChecked('tagging_write_enabled', true),
          skip_unchanged_ratings: getChecked('tagging_skip_unchanged', true),
          sync_album_tags_on_scan: getChecked('tagging_sync_album_scan', true),
          write_options: {
            ratings_only: getChecked('tagging_ratings_only', false),
            fill_missing_only: getChecked('tagging_fill_missing_only', false),
            embed_lyrics: getChecked('tagging_embed_lyrics', false)
          },
          preserve_file_timestamps: getChecked('tagging_preserve_timestamps', true),
          // Queue file tag writes onto a worker pool instead of blocking the
          // scan. Read by ``get_tagging_config``; the live tree emits it too.
          defer_file_writes: getChecked('tagging_defer_writes', true)
        }
      ),
      genres: Object.assign(
        {},
        (global.pageConfig && global.pageConfig.genres) || {},
        {
          min_weight: parseFloat(getValue('genre_min_weight', '0.25')) ?? 0.25,
          junk_filter: getChecked('genre_junk_filter', true),
          weights: {
            musicbrainz: parseFloat(getValue('genre_weight_musicbrainz', '0.40')) || 0.40,
            discogs: parseFloat(getValue('genre_weight_discogs', '0.25')) || 0.25,
            audiodb: parseFloat(getValue('genre_weight_audiodb', '0.20')) || 0.20,
            essentia: parseFloat(getValue('genre_weight_essentia', '0.20')) || 0.20,
            lastfm: parseFloat(getValue('genre_weight_lastfm', '0.10')) || 0.10,
            listenbrainz: parseFloat(getValue('genre_weight_listenbrainz', '0.15')) || 0.15,
            navidrome: parseFloat(getValue('genre_weight_navidrome', '0.30')) || 0.30,
            manual: parseFloat(getValue('genre_weight_manual', '0.30')) || 0.30
          },
          synonyms: (() => {
            const synonyms = {};
            getValue('genre_synonyms', '').split('\n').forEach((line) => {
              const colonIndex = line.indexOf(':');
              if (colonIndex > 0) {
                const from = line.slice(0, colonIndex).trim().toLowerCase();
                const to = line.slice(colonIndex + 1).trim().toLowerCase();
                if (from && to) {
                  synonyms[from] = to;
                }
              }
            });
            return synonyms;
          })(),
          // The canonical selection engine. Carried through Object.assign so any
          // key the page does not render (keep_together / conditional_keep, which
          // are list-shaped and awkward in a form) survives a save instead of
          // being dropped.
          selection: collectGenreSelectionConfig(),
          // The genre RE-EVALUATION / Playlist Resync file behaviour. Read by
          // ``genre_resync_service._resync_tag_options``. Only changed files are
          // retagged; the rescan is a normal (quick) Navidrome scan.
          resync: Object.assign(
            {},
            (global.pageConfig && global.pageConfig.genres && global.pageConfig.genres.resync) || {},
            {
              write_file_tags: getChecked('genre_resync_write_file_tags', true),
              sync_navidrome: getChecked('genre_resync_sync_navidrome', true),
            }
          )
        }
      ),
      // ⚠️ MERGED over pageConfig, per service. ``save_config`` replaces the
      // whole section, and ``get_config`` populates ``lastfm.api_secret`` from
      // the env/legacy key — a bare literal here DELETED that secret on every
      // save. Any un-rendered sibling (e.g. a spotify block) now survives too.
      api_integrations: (() => {
        const _api = (global.pageConfig && global.pageConfig.api_integrations) || {};
        return Object.assign({}, _api, {
          lastfm: Object.assign({}, _api.lastfm || {}, {
            enabled: getChecked('api_lastfm_enabled'),
            api_key: getValue('api_lastfm_api_key')
          }),
          listenbrainz: Object.assign({}, _api.listenbrainz || {}, {
            enabled: getChecked('api_listenbrainz_enabled'),
            token: getValue('api_listenbrainz_token')
          }),
          discogs: Object.assign({}, _api.discogs || {}, {
            enabled: getChecked('api_discogs_enabled'),
            token: getValue('api_discogs_token')
          }),
          musicbrainz: Object.assign({}, _api.musicbrainz || {}, {
            enabled: getChecked('api_musicbrainz_enabled', true)
          }),
          audiodb: Object.assign({}, _api.audiodb || {}, {
            enabled: getChecked('api_audiodb_enabled'),
            api_key: getValue('api_audiodb_api_key')
          }),
          // Billable third-party image API. Only used by the Top Genre playlist
          // covers (playlists.genre_playlist_ai_cover_enabled).
          gemini: Object.assign({}, _api.gemini || {}, {
            enabled: getChecked('api_gemini_enabled'),
            api_key: getValue('api_gemini_api_key'),
            model: getValue('api_gemini_model', 'gemini-2.5-flash-image') || 'gemini-2.5-flash-image'
          })
        });
      })(),
      strip_parentheses_filters: Array.from(document.querySelectorAll('#stripKeywordsList .badge'))
        .map((badge) => badge.childNodes[0].textContent.trim())
        .filter(Boolean),
      upcoming_releases: { sources: getUpcomingSourcesForSave() },
      essentia: {
        script_path: getValue('essentia_script_path'),
        models_dir: getValue('essentia_models_dir'),
        mood_threshold: parseFloat(getValue('essentia_mood_threshold', '0.005')) || 0.005,
        per_file_timeout: parseInt(getValue('essentia_per_file_timeout', '300')) || 300,
        json_output_dir: getValue('essentia_json_output_dir'),
        tag_moods: getChecked('essentia_tag_moods', true),
        parse_json_features: getChecked('essentia_parse_json_features', true),
        delete_json_after_import: getChecked('essentia_delete_json_after_import', true),
        tag_genres: getChecked('essentia_tag_genres'),
        num_genres: parseInt(getValue('essentia_num_genres', '3')) || 3,
        genre_threshold: parseFloat(getValue('essentia_genre_threshold', '15')) || 15.0,
        genre_format: getValue('essentia_genre_format', 'parent_child')
      }
    };
    // Legacy feature keys have no readers in the current codebase — never
    // persist them (they were previously re-saved from pageConfig on every save).
    LEGACY_FEATURE_KEYS.forEach((key) => delete config.features[key]);
    return config;
  }

  // ── File name format preview (preserved) ────────────────────────────────

  const FORMAT_PREVIEW_TRACK = {
    album_artist: 'Imagine Dragons',
    year: '2015',
    album: 'Smoke + Mirrors',
    track_number: '4',
    disc_number: '1',
    artist: 'Imagine Dragons',
    title: 'Radioactive',
  };

  function _formatTrackNumberPreview(trackNumber, discNumber) {
    const disc = discNumber ? parseInt(String(discNumber).split('/')[0], 10) : 1;
    const track = trackNumber ? parseInt(String(trackNumber).split('/')[0], 10) : 0;
    if (Number.isNaN(track)) return '00';
    if (disc > 1) return `${disc}${String(track).padStart(2, '0')}`;
    return String(track).padStart(2, '0');
  }

  function _extractYearPreview(value) {
    const m = String(value || '').match(/(19|20)\d{2}/);
    return m ? m[0] : 'Unknown';
  }

  function _sanitizeSegmentPreview(value) {
    return String(value || '').replace(/[<>:"|?*\\]/g, '_').trim().replace(/^\.+|\.+$/g, '');
  }

  function updateFileNameFormatPreview() {
    const input = document.getElementById('downloads_file_name_format');
    const panel = document.getElementById('fileNameFormatPreview');
    const pathEl = document.getElementById('fileNameFormatPreviewPath');
    if (!input || !panel || !pathEl) return;
    const fmt = input.value.trim() || '{album_artist}/{year} - {album}/{track_number}. {artist} - {title}';
    const t = FORMAT_PREVIEW_TRACK;
    const vars = {
      album_artist: _sanitizeSegmentPreview(t.album_artist),
      year: _extractYearPreview(t.year),
      album: _sanitizeSegmentPreview(t.album),
      track_number: _formatTrackNumberPreview(t.track_number, t.disc_number),
      artist: _sanitizeSegmentPreview(t.artist),
      title: _sanitizeSegmentPreview(t.title),
    };
    let rendered;
    try {
      rendered = fmt.replace(/\{(\w+)\}/g, (_, key) => (key in vars ? vars[key] : `{${key}}`));
    } catch (err) {
      rendered = fmt;
    }
    // Sanitize each path segment, mirroring the backend's _build_target_path.
    const parts = rendered
      .replace(/\\/g, '/')
      .replace(/^\/+/, '')
      .split('/')
      .map((seg) => _sanitizeSegmentPreview(seg))
      .filter((seg) => seg && seg !== '.' && seg !== '..');
    const relativePath = parts.join('/') || 'Unknown Artist';
    pathEl.textContent = '/music/' + relativePath + '.flac';
    panel.classList.remove('d-none');
  }

  // ── Save (preserved section labels, rebuilt save flow) ──────────────────

  const SECTION_LABELS = {
    navidrome_users: 'Music Users',
    matching: 'Track Matching',
    logging: 'Logging',
    slskd: 'slskd / Soulseek',
    wikidata: 'Artist Biography',
    queue: 'Queue Matching',
    lastfm: 'Last.fm Advanced',
    filesystem: 'File System',
    playlists: 'Essential Playlists',
    downloads: 'Downloads',
    watcher: 'Automation Services',
    features: 'Features & Schedulers',
    single_detection: 'Single Detection & Star Ratings',
    popularity: 'Popularity Weights',
    tagging: 'File Metadata (Tag Writing)',
    genres: 'Genre Aggregation',
    api_integrations: 'API Integrations',
    strip_parentheses_filters: 'Search Filters',
    upcoming_releases: 'Upcoming Releases Sources',
    essentia: 'Essentia Mood & Genre Scan',
  };

  function summarizeChangedSections(nextConfig, prevConfig) {
    const changed = [];
    const prev = prevConfig || {};
    Object.keys(nextConfig || {}).forEach((key) => {
      if (JSON.stringify(nextConfig[key] ?? null) !== JSON.stringify(prev[key] ?? null)) {
        changed.push(SECTION_LABELS[key] || key);
      }
    });
    return changed;
  }

  function validateNumericBounds() {
    const problems = [];
    document.querySelectorAll('#configForm input[type="number"]').forEach((input) => {
      if (!input.value && !input.required) return;
      const val = parseFloat(input.value);
      if (Number.isNaN(val)) return;
      const min = input.min !== '' && input.min != null ? parseFloat(input.min) : null;
      const max = input.max !== '' && input.max != null ? parseFloat(input.max) : null;
      const labelEl = input.closest('.col-12, .col-md-3, .col-md-4, .col-md-6, .col-sm-6, .col-lg-3, .col-lg-4, .col-6')?.querySelector('label');
      const label = (labelEl ? labelEl.textContent.trim() : input.id || 'field').replace(/\s+/g, ' ');
      if (min != null && val < min) problems.push(`${label}: ${val} is below the minimum ${min}`);
      if (max != null && val > max) problems.push(`${label}: ${val} exceeds the maximum ${max}`);
    });
    return problems;
  }

  function saveConfig() {
    const saveBtn = document.getElementById('saveBtn');
    if (!saveBtn) {
      showToast('Error', 'Save button not found in DOM', 'error');
      return;
    }

    // Collection must be guarded: a missing input or malformed field throws
    // before the request starts. withBusy restores the button in a finally,
    // so the old 60s "safetyReset" timer is no longer needed.
    let config;
    try {
      config = buildConfigObject();
    } catch (err) {
      console.error('[saveConfig] buildConfigObject failed:', err);
      showToast('Error', 'Could not collect config: ' + (err && err.message ? err.message : err), 'error');
      return;
    }

    // Client-side bounds check before the payload hits the server — an
    // out-of-range value would otherwise be silently clamped by the backend
    // or reject the whole save.
    const numericProblems = validateNumericBounds();
    if (numericProblems.length > 0) {
      showToast('Error', 'Please fix these values: ' + numericProblems.join(' • '), 'error');
      return;
    }

    const url = document.querySelector('form#configForm')?.dataset?.saveUrl || '/config/save-json';

    return global.buttonState.withBusy(saveBtn, 'Saving…', async () => {
      try {
        const data = await global.api.postJson(url, config, { timeoutMs: SAVE_TIMEOUT_MS });

        if (!data.success) {
          showToast('Error', data.error || 'Failed to save configuration', 'error');
          return;
        }

        const changed = summarizeChangedSections(config, global.pageConfig);
        showToast('Success', changed.length
          ? 'Configuration saved — updated: ' + changed.join(', ')
          : 'Configuration saved (no sections changed)', 'success');

        // Becomes the baseline for the next save's change summary.
        global.pageConfig = config;
        // The page now reflects what is stored, so re-baseline the snapshot and
        // clear the unsaved-changes bar (it compares against the LOADED values,
        // not the shipped defaults, so a recount alone would not clear it).
        if (typeof snapshotConfigLoadedValues === 'function') {
          document.querySelectorAll('#configForm [data-config-loaded]').forEach(function (el) {
            delete el.dataset.configLoaded;
          });
          snapshotConfigLoadedValues();
          refreshConfigDirtyState();
        }
      } catch (error) {
        showToast('Error', error.message || 'Unknown error', 'error');
      }
    });
  }

  // ── Raw YAML editor ───────────────────────────────────────────────────

  async function saveRawYaml() {
    const saveBtn = document.querySelector('#rawYamlModal .btn-primary');
    const content = document.getElementById('config_content').value;
    const url = document.querySelector('#rawYamlModal')?.dataset?.saveUrl || '/config/editor';

    return global.buttonState.withBusy(saveBtn, 'Saving…', async () => {
      try {
        const formData = new FormData();
        formData.append('config_content', content);

        // FormData must not carry an explicit Content-Type — the browser
        // sets the multipart boundary.
        const response = await fetch(url, { method: 'POST', body: formData });

        // The original had NO ok check here, so a 500 reported success and
        // closed the modal on a save that had actually failed.
        if (!response.ok) {
          const text = await response.text().catch(() => '');
          throw new Error(text.slice(0, 200) || `Save failed (HTTP ${response.status})`);
        }

        showToast('Success', 'Configuration saved successfully', 'success');
        const modalEl = document.getElementById('rawYamlModal');
        if (modalEl && global.modal) global.modal.hide(modalEl);
      } catch (error) {
        showToast('Error', error.message, 'error');
      }
    });
  }

  // ── Ratings sync ──────────────────────────────────────────────────────

  async function syncRatingsNow() {
    const btn = document.getElementById('syncRatingsNowBtn');
    if (!btn) return;

    return global.buttonState.withBusy(btn, 'Syncing…', async () => {
      try {
        const data = await global.api.postJson('/api/navidrome/ratings/sync-now', {});
        if (data.success === false) {
          showToast('Sync Failed', data.error || 'Failed to sync ratings', 'error');
          return;
        }

        const users = Array.isArray(data.users) ? data.users : [];
        const withErrors = users.filter((u) => (u.failed || 0) > 0);
        const summary = `Synced ${data.synced_total || 0}/${data.attempted_total || 0} ` +
          `rating updates across ${data.users_total || 0} user(s)`;

        if (withErrors.length > 0) {
          const names = withErrors
            .map((u) => u.display_name || u.username || 'Unknown user')
            .join(', ');
          showToast('Partial Sync Complete', `${summary}. Issues: ${names}`, 'warning');
        } else {
          showToast('Sync Complete', summary, 'success');
        }
      } catch (error) {
        showToast('Sync Failed', error.message || 'Network error while syncing ratings', 'error');
      }
    });
  }

  async function toggleSyncRatingsToAllUsers(enabled) {
    const revert = () => {
      const toggle = document.getElementById('syncRatingsToAllUsersToggle');
      if (toggle) toggle.checked = !enabled;
    };

    try {
      const data = await global.api.postJson('/api/features/update', {
        sync_ratings_to_all_users: enabled,
      });
      if (data.success === false) {
        showToast('Error', data.error || 'Failed to update setting', 'error');
        revert();
        return;
      }
      showToast('Setting Saved', enabled
        ? 'Star ratings will be synced to all Navidrome users after each scan and for individual track ratings.'
        : 'Star ratings will only be synced to the primary Navidrome user.', 'success');
    } catch (error) {
      // The original reverted on a rejected response but not on a thrown
      // network error, leaving the checkbox showing a state never saved.
      showToast('Error', error.message || 'Network error', 'error');
      revert();
    }
  }

  // ── Multi-user management (preserved) ───────────────────────────────────

  function addNewUser() {
    const container = document.getElementById('usersContainer');
    const emptyMessage = document.getElementById('emptyUsersMessage');
    if (emptyMessage) emptyMessage.remove();
    const existingCards = container.querySelectorAll('.user-card');
    const userIndex = existingCards.length;

    const userCard = document.createElement('div');
    userCard.className = 'user-card mb-4 p-3 border rounded';
    userCard.setAttribute('data-user-index', userIndex);
    userCard.innerHTML = `
      <div class="d-flex justify-content-between align-items-center mb-3">
        <h6 class="mb-0">User ${userIndex + 1}: <span class="user-display-value">New User</span></h6>
        <button type="button" class="btn btn-sm btn-outline-danger" onclick="removeUser(${userIndex})">
          <i class="bi bi-trash"></i> Remove
        </button>
      </div>
      <div class="mb-3">
        <h6 class="text-primary mb-2"><i class="bi bi-music-note-beamed"></i> Navidrome</h6>
        <div class="row g-2">
          <div class="col-12">
            <label class="form-label form-label-sm">Display Name</label>
            <input type="text" class="form-control form-control-sm user-display-name" placeholder="My Name" onchange="updateUserTitle(this)">
          </div>
          <div class="col-12">
            <label class="form-label form-label-sm">Navidrome Base URL</label>
            <input type="text" class="form-control form-control-sm user-nav-url" placeholder="http://localhost:4533">
          </div>
          <div class="col-12 col-sm-6">
            <label class="form-label form-label-sm">Username</label>
            <input type="text" class="form-control form-control-sm user-nav-username" placeholder="username">
          </div>
          <div class="col-12 col-sm-6">
            <label class="form-label form-label-sm">Password</label>
            <input type="password" class="form-control form-control-sm user-nav-password" placeholder="••••••••">
          </div>
        </div>
      </div>
      <div class="mb-3">
        <h6 class="text-info mb-2"><i class="bi bi-database-fill"></i> Last.fm</h6>
        <div class="row g-2">
          <div class="col-12">
            <label class="form-label form-label-sm">Last.fm Username</label>
            <input type="text" class="form-control form-control-sm user-lastfm-username" placeholder="lastfm_username">
            <small class="form-text text-muted">Your Last.fm username (for personalized recommendations)</small>
          </div>
        </div>
      </div>
      <div class="mb-3">
        <h6 class="text-secondary mb-2"><i class="bi bi-headphones"></i> ListenBrainz</h6>
        <div class="row g-2">
          <div class="col-12">
            <label class="form-label form-label-sm">ListenBrainz User Token</label>
            <input type="text" class="form-control form-control-sm user-listenbrainz-token" placeholder="listenbrainz_user_token">
            <small class="form-text text-muted">Your ListenBrainz personal token from <a href="https://listenbrainz.org/settings/" target="_blank">listenbrainz.org/settings/</a></small>
          </div>
        </div>
      </div>
    `;
    container.appendChild(userCard);
  }

  function removeUser(idx) {
    const userCards = document.querySelectorAll('.user-card');
    if (userCards[idx]) userCards[idx].remove();
  }

  function updateUserTitle(displayNameInput) {
    const userCard = displayNameInput.closest('.user-card');
    if (!userCard) return;
    const displayValue = userCard.querySelector('.user-display-value');
    if (displayValue) displayValue.textContent = displayNameInput.value.trim() || 'New User';
  }

  // ── Essentia model download ───────────────────────────────────────────

  function essentiaSetStatusText(msg) {
    const el = document.getElementById('essentia-download-status-text');
    if (el) el.textContent = msg;
  }

  function toggleEssentiaGenreSettings() {
    const cb = document.getElementById('essentia_tag_genres');
    const panel = document.getElementById('essentia-genre-settings');
    if (panel) panel.classList.toggle('d-none', !cb || !cb.checked);
  }

  function stopEssentiaPoll() {
    if (essentiaPoller) {
      essentiaPoller.stop();
      essentiaPoller = null;
    }
  }

  async function startEssentiaDownload() {
    const btn = document.getElementById('btn-essentia-download');

    await global.buttonState.withBusy(btn, 'Starting…', async () => {
      try {
        const data = await global.api.postJson('/api/essentia/download-models', {});
        if (data.status === 'already_running') {
          essentiaSetStatusText('Download already in progress…');
          document.getElementById('essentia-download-status')?.classList.remove('d-none');
        }
      } catch (error) {
        showToast('Error', 'Could not start Essentia download: ' + error.message, 'error');
        return;
      }
    });
    pollEssentiaDownloadStatus();
  }

  /**
   * Render one poll of the download status.
   * @returns {boolean} true when the job is finished and polling should stop
   */
  function renderEssentiaStatus(data) {
    const CLONE_PCT = 10;
    const DOWNLOAD_RANGE_PCT = 85;
    const EXPECTED_FILES = 5;

    const statusDiv = document.getElementById('essentia-download-status');
    const bar = document.getElementById('essentia-download-bar');
    const btn = document.getElementById('btn-essentia-download');
    if (!bar || !btn) return true;

    if (!data || data.status === 'idle') {
      if (statusDiv) statusDiv.classList.add('d-none');
      btn.disabled = false;
      btn.innerHTML = '<i class="bi bi-cloud-download"></i> Download Models &amp; Script';
      return true;
    }

    if (statusDiv) statusDiv.classList.remove('d-none');
    const total = data.files_total || EXPECTED_FILES;
    const done = data.files_done || 0;
    bar.classList.remove('bg-success', 'bg-danger');
    bar.classList.add('progress-bar-striped', 'progress-bar-animated');

    if (data.status === 'complete' || data.status === 'installed') {
      bar.style.width = '100%';
      bar.classList.remove('progress-bar-animated');
      bar.classList.add('bg-success');
      const where = data.models_dir ? ' — models saved to ' + data.models_dir : '';
      essentiaSetStatusText((data.status === 'installed'
        ? 'Models already installed'
        : 'Download complete') + where);
      btn.disabled = true;
      btn.innerHTML = '<i class="bi bi-check-circle"></i> Models Installed';
      return true;
    }

    if (data.status === 'error') {
      bar.classList.remove('progress-bar-animated');
      bar.classList.add('bg-danger');
      bar.style.width = '100%';
      essentiaSetStatusText('Error: ' + (data.error || 'unknown error'));
      btn.disabled = false;
      btn.innerHTML = '<i class="bi bi-cloud-download"></i> Retry Download';
      return true;
    }

    const pct = data.status === 'cloning_script'
      ? CLONE_PCT
      : Math.max(CLONE_PCT, Math.round(CLONE_PCT + (done / total) * DOWNLOAD_RANGE_PCT));
    bar.style.width = pct + '%';
    essentiaSetStatusText(data.current_step || 'Downloading…');
    btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1" role="status"></span> Downloading…';
    return false;
  }

  /**
   * Poll the Essentia download until it finishes.
   *
   * Bounded. The original rescheduled itself on BOTH the success and the
   * error path with no cap, so a 404 on the status route (or a download
   * stuck on "downloading") polled every few seconds for the life of the page.
   */
  function pollEssentiaDownloadStatus() {
    stopEssentiaPoll();

    essentiaPoller = global.poller.create({
      interval: ESSENTIA_POLL_MS,
      maxAttempts: ESSENTIA_MAX_POLLS,
      pauseWhenHidden: false,   // a model download must finish unattended
      onTick: async (ctx) => {
        const data = await global.api.getJson('/api/essentia/download-status');
        if (renderEssentiaStatus(data)) ctx.stop();
      },
      onTimeout: () => {
        essentiaSetStatusText('Timed out waiting for the download to finish.');
        const btn = document.getElementById('btn-essentia-download');
        if (btn) {
          btn.disabled = false;
          btn.innerHTML = '<i class="bi bi-cloud-download"></i> Retry Download';
        }
      },
    });
    essentiaPoller.start();
  }

  // ── Upcoming releases sources (preserved) ───────────────────────────────

  let upcomingSources = [];

  // Valid Wikipedia column types (order matters: position in the table).
  const UPCOMING_COLUMN_TYPES = ['day', 'artist', 'album', 'genre'];

  function buildColumnSelects(prefix, values) {
    const current = Array.isArray(values) && values.length ? values : ['day', 'artist', 'album'];
    let html = '<div class="row g-2">';
    for (let i = 0; i < 4; i++) {
      html += `<div class="col-6 col-md-3">
        <label class="form-label small fw-normal text-muted">Column ${i + 1}</label>
        <select class="form-select form-select-sm" id="${prefix}col${i}">
          <option value="">— none —</option>`;
      UPCOMING_COLUMN_TYPES.forEach((t) => {
        const sel = current[i] === t ? ' selected' : '';
        html += `<option value="${t}"${sel}>${t}</option>`;
      });
      html += '</select></div>';
    }
    return html + '</div>';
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
    const config = global.pageConfig || {};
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
    if (!key || !name || !url) { showToast('Error', 'Key, name, and URL are required', 'warning'); return; }
    const keyErr = validateSourceKey(key, upcomingSources.map((s) => s.key).filter((_, i) => i !== idx));
    if (keyErr) { showToast('Error', keyErr, 'warning'); return; }
    const cols = readColumnSelects('editSrcCols_' + idx + '_');
    if (!cols.includes('artist') || !cols.includes('album')) {
      showToast('Error', 'Column order must include both "artist" and "album"', 'warning'); return;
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
    if (!key || !name || !url) { showToast('Error', 'Key, name, and URL are required', 'warning'); return; }
    const keyErr = validateSourceKey(key, upcomingSources.map((s) => s.key));
    if (keyErr) { showToast('Error', keyErr, 'warning'); return; }
    const cols = readColumnSelects('newSrcCol');
    if (!cols.includes('artist') || !cols.includes('album')) {
      showToast('Error', 'Column order must include both "artist" and "album"', 'warning'); return;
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

  // ── Retry scheduler ───────────────────────────────────────────────────

  async function getRetrySchedulerStatus() {
    const statusIcon = document.getElementById('schedulerStatusIcon');
    const statusText = document.getElementById('schedulerStatusText');
    const statusDetail = document.getElementById('schedulerStatusDetail');
    const startBtn = document.getElementById('startSchedulerBtn');
    const stopBtn = document.getElementById('stopSchedulerBtn');

    // Nothing to paint — this page has no scheduler panel.
    if (!statusIcon && !statusText && !statusDetail && !startBtn && !stopBtn) return;

    let data;
    try {
      data = await global.api.getJson('/api/downloads/scheduler/status');
    } catch (error) {
      console.error('Error getting scheduler status:', error);
      if (statusDetail) statusDetail.textContent = 'Unable to load status';
      return;
    }

    const isRunning = !!data.running;

    if (statusIcon) {
      statusIcon.className = isRunning
        ? 'bi bi-circle-fill text-success'
        : 'bi bi-circle-fill text-muted';
      statusIcon.title = isRunning ? 'Running' : 'Stopped';
    }

    if (statusText) statusText.textContent = isRunning ? 'Running' : 'Stopped';

    if (statusDetail) {
      statusDetail.innerHTML = isRunning
        ? '<span class="badge bg-success"><i class="bi bi-play-circle"></i> Running</span>' +
          ' - Retry scheduler is actively monitoring and retrying failed downloads' +
          ' every configured interval.'
        : '<span class="badge bg-secondary"><i class="bi bi-stop-circle"></i> Stopped</span>' +
          ' - Retry scheduler is not running. Click "Start" to begin automatic' +
          ' retry management.';
    }

    if (startBtn) startBtn.disabled = isRunning;
    if (stopBtn) stopBtn.disabled = !isRunning;
  }

  async function startRetryScheduler() {
    const btn = document.getElementById('startSchedulerBtn');

    await global.buttonState.withBusy(btn, 'Starting…', async () => {
      try {
        const data = await global.api.postJson('/api/downloads/scheduler/start', {});
        if (!data.success) {
          showToast('Error', data.error || 'Failed to start scheduler', 'error');
          return;
        }
        showToast('Success', 'Retry scheduler started', 'success');
      } catch (error) {
        showToast('Error', 'Network error: ' + error.message, 'error');
      }
    });

    setTimeout(getRetrySchedulerStatus, 500);
  }

  async function stopRetryScheduler() {
    const btn = document.getElementById('stopSchedulerBtn');

    await global.buttonState.withBusy(btn, 'Stopping…', async () => {
      try {
        const data = await global.api.postJson('/api/downloads/scheduler/stop', {});
        if (!data.success) {
          showToast('Error', data.error || 'Failed to stop scheduler', 'error');
          return;
        }
        showToast('Warning', 'Retry scheduler stopped', 'warning');
      } catch (error) {
        showToast('Error', 'Network error: ' + error.message, 'error');
      }
    });

    setTimeout(getRetrySchedulerStatus, 500);
  }

  // ── Queue metadata heal ───────────────────────────────────────────────

  // Re-aligns imported downloads with the release their queue entry names.
  // Preview is a dry run and writes nothing, so it is always safe to press.
  function runMetadataHeal(dryRun) {
    const out = document.getElementById('downloads_heal_result');
    const btn = document.getElementById(dryRun ? 'downloads_heal_preview' : 'downloads_heal_run');
    const original = btn ? btn.innerHTML : '';

    if (dryRun && !confirm(
      'Preview checks each queue entry that names a release against the tracks it '
      + 'produced. Nothing is written and this can take a while on a large library '
      + '(one MusicBrainz lookup per release). Continue?'
    )) {
      return;
    }
    if (!dryRun && !confirm(
      'Heal now will REWRITE the database rows AND the file tags of any track whose '
      + 'album identity does not match the release its queue entry names. Continue?'
    )) {
      return;
    }

    if (btn) {
      btn.disabled = true;
      btn.innerHTML = '<span class="spinner-border spinner-border-sm me-2"></span>Working...';
    }
    if (out) out.textContent = dryRun ? 'Checking...' : 'Healing...';

    const limitField = document.getElementById('downloads_heal_limit');
    const limit = limitField ? parseInt(limitField.value || '0', 10) || 0 : 0;

    fetch('/api/downloads/metadata-heal', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ dry_run: dryRun, limit: limit })
    })
    .then(r => {
      const contentType = r.headers.get('content-type') || '';
      if (!contentType.includes('application/json')) {
        throw new Error('Server returned non-JSON response (HTML or plain text)');
      }
      return r.json();
    })
    .then(data => {
      if (data.error) throw new Error(data.error);

      const found = (data.albums || []).length;
      const verb = dryRun ? 'would be corrected' : 'corrected';
      let text = `${data.examined} queue entry(s) checked across ${data.releases} release(s); `
        + `${found} album(s) ${verb}`;
      if (!dryRun) {
        text += ` — ${data.tracks_updated} track row(s), ${data.files_written} file(s) written`;
        if (data.files_failed) text += `, ${data.files_failed} FAILED`;
      }
      if (out) out.textContent = text;

      if (found) {
        // Name what changed: "3 albums corrected" is not actionable on its own.
        const detail = (data.albums || []).slice(0, 10).map(a =>
          `${a.artist || '?'} - ${a.album || '?'} (${(a.fields || []).join(', ')})`
        );
        if (found > detail.length) detail.push(`... and ${found - detail.length} more`);
        console.log('[metadata-heal]', data);
        showToast(
          dryRun ? 'Heal Preview' : 'Metadata Heal',
          `${found} album(s) ${verb}:\n` + detail.join('\n'),
          dryRun ? 'info' : 'success'
        );
      } else {
        showToast(
          dryRun ? 'Heal Preview' : 'Metadata Heal',
          'Nothing to correct — every checked track already matches the release its queue entry names.',
          'success'
        );
      }
    })
    .catch(e => {
      if (out) out.textContent = 'Failed: ' + e.message;
      showToast('Error', 'Metadata heal failed: ' + e.message, 'error');
    })
    .finally(() => {
      if (btn) {
        btn.disabled = false;
        btn.innerHTML = original;
      }
    });
  }

  // ── Safe shutdown ─────────────────────────────────────────────────────

  // Quiesces the app so PostgreSQL can be stopped cleanly. Closing the pool is
  // the part that makes `docker compose stop db` a clean stop instead of a
  // force-kill: PostgreSQL's SIGTERM shutdown waits for clients, and pooled
  // connections count.
  function renderSafeShutdownStatus(data) {
    const box = document.getElementById('safe_shutdown_status');
    if (!box) return;

    if (data.error) {
      box.textContent = 'Error: ' + data.error;
      return;
    }

    const lines = [];
    if (!data.requested) {
      lines.push('● NORMAL OPERATION — not quiesced.');
      lines.push('  Run "Prepare for Database Stop" before stopping PostgreSQL.');
    } else if (data.safe_to_stop) {
      lines.push('✔ SAFE TO STOP — no scans running, queue idle, connections released.');
      lines.push('  On the host:  docker compose stop db');
      lines.push('  Then update PostgreSQL and:  docker compose start db');
    } else {
      lines.push('● STILL BUSY — do not stop the database yet.');
      lines.push('  Scans running:  ' + ((data.active_scans || []).join(', ') || 'none'));
      lines.push('  Queue items:    ' + (data.queue_items || 0));
    }
    lines.push('');
    lines.push('  Scheduler:      ' + (data.scheduler || 'unknown') + (data.scheduler_paused ? ' (paused)' : ''));
    lines.push('  Quiesced since: ' + (data.requested_at || '—'));
    if (data.seconds_until_expiry !== undefined && data.seconds_until_expiry !== null) {
      const mins = Math.floor(data.seconds_until_expiry / 60);
      lines.push('  Auto-resume in: ' + mins + ' min');
    }
    box.textContent = lines.join('\n');
    box.className = data.safe_to_stop
      ? 'border rounded p-2 small bg-body-tertiary border-success'
      : 'border rounded p-2 small bg-body-tertiary';
  }

  function getSafeShutdownStatus() {
    fetch('/api/maintenance/safe-shutdown')
      .then(r => {
        const ct = r.headers.get('content-type') || '';
        if (!ct.includes('application/json')) {
          throw new Error('Server returned non-JSON response');
        }
        return r.json();
      })
      .then(renderSafeShutdownStatus)
      .catch(e => renderSafeShutdownStatus({ error: e.message }));
  }

  function prepareSafeShutdown() {
    const btn = document.getElementById('safe_shutdown_prepare');
    const original = btn ? btn.innerHTML : '';
    if (!confirm(
      'Prepare for a database stop?\n\n'
      + 'This pauses the scheduler, stops running scans, idles the queue worker and '
      + 'closes the connection pool. It is reversible — use "Resume Normal Operation" '
      + 'afterwards, and it also resumes by itself after the configured timeout.'
    )) {
      return;
    }
    if (btn) {
      btn.disabled = true;
      btn.innerHTML = '<span class="spinner-border spinner-border-sm me-2"></span>Draining...';
    }

    fetch('/api/maintenance/safe-shutdown', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ drain: true, reason: 'config page' })
    })
    .then(r => {
      const ct = r.headers.get('content-type') || '';
      if (!ct.includes('application/json')) {
        throw new Error('Server returned non-JSON response');
      }
      return r.json();
    })
    .then(data => {
      if (data.error) throw new Error(data.error);
      renderSafeShutdownStatus(data);
      if (data.safe_to_stop) {
        showToast('Safe Shutdown', 'Ready. You can now stop the database.', 'success');
      } else {
        showToast(
          'Safe Shutdown',
          'Quiesced, but work is still finishing: '
          + ((data.active_scans || []).join(', ') || 'none')
          + ' scan(s), ' + (data.queue_items || 0) + ' queue item(s). Re-check before stopping.',
          'warning'
        );
      }
    })
    .catch(e => showToast('Error', 'Safe shutdown failed: ' + e.message, 'error'))
    .finally(() => {
      if (btn) {
        btn.disabled = false;
        btn.innerHTML = original;
      }
    });
  }

  function cancelSafeShutdown() {
    const btn = document.getElementById('safe_shutdown_cancel');
    const original = btn ? btn.innerHTML : '';
    if (btn) {
      btn.disabled = true;
      btn.innerHTML = '<span class="spinner-border spinner-border-sm me-2"></span>Resuming...';
    }
    fetch('/api/maintenance/safe-shutdown/cancel', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' }
    })
    .then(r => {
      const ct = r.headers.get('content-type') || '';
      if (!ct.includes('application/json')) {
        throw new Error('Server returned non-JSON response');
      }
      return r.json();
    })
    .then(data => {
      if (data.error) throw new Error(data.error);
      renderSafeShutdownStatus(data);
      showToast('Safe Shutdown', 'Normal operation resumed.', 'success');
    })
    .catch(e => showToast('Error', 'Could not resume: ' + e.message, 'error'))
    .finally(() => {
      if (btn) {
        btn.disabled = false;
        btn.innerHTML = original;
      }
    });
  }

  // ── Genre selection engine ────────────────────────────────────────────

  // The canonical-vocabulary engine's settings. Kept separate from the legacy
  // "Source Weights" block because the two engines use different models: the
  // legacy values were tuned for vote counting, these follow provider TRUST.
  function collectGenreSelectionConfig() {
    const entityWeights = {
      track: parseFloat(getValue('genre_entity_track', '1.00')) || 0,
      album: parseFloat(getValue('genre_entity_album', '0.70')) || 0,
      artist: parseFloat(getValue('genre_entity_artist', '0.35')) || 0
    };

    const sourceWeights = {};
    document.querySelectorAll('[id^="genre_sel_weight_"]').forEach(el => {
      const key = el.id.replace('genre_sel_weight_', '');
      const value = parseFloat(el.value);
      if (key && !Number.isNaN(value)) sourceWeights[key] = value;
    });

    const companions = String(getValue('genre_selection_nu_companions', '') || '')
      .split(',')
      .map((value) => value.trim())
      .filter(Boolean);

    // ⚠️ This object REPLACES the whole ``genres.selection`` block on save (the
    // route carries forward only TOP-LEVEL sections, not nested sub-objects), so
    // we start from the EXISTING block and overwrite only what the form surfaces.
    // That keeps backend-read keys the page does not expose from being deleted,
    // and surfaces the collection-policy keys that used to be dropped here.
    const existing = (global.pageConfig && global.pageConfig.genres
      && global.pageConfig.genres.selection) || {};
    const selection = Object.assign({}, existing, {
      enabled: getChecked('genre_selection_enabled', true),
      max_genres: parseInt(getValue('genre_selection_max', '4'), 10) || 4,
      selection_pool: parseInt(getValue('genre_selection_pool', '6'), 10) || 6,
      family_slot_limit: parseInt(getValue('genre_selection_family_limit', '2'), 10) || 2,
      // Collection policy.
      metal_suppresses_rock: getChecked('genre_selection_metal_suppresses_rock', true),
      nu_metal_exception: getChecked('genre_selection_nu_metal_exception', true),
      remove_generic_parents: getChecked('genre_selection_remove_generic_parents', true),
      entity_weights: entityWeights,
      source_weights: sourceWeights,
      thresholds: Object.assign({}, existing.thresholds || {}, {
        first: parseFloat(getValue('genre_threshold_first', '0.60')) || 0,
        second: parseFloat(getValue('genre_threshold_second', '0.45')) || 0,
        third: parseFloat(getValue('genre_threshold_third', '0.35')) || 0
      }),
      relative_floor: parseFloat(getValue('genre_selection_relative', '0.45')) || 0
    });
    // Omitted when the box is cleared, so clearing actually takes effect.
    if (companions.length) {
      selection.nu_metal_rock_companions = companions;
    } else {
      delete selection.nu_metal_rock_companions;
    }
    return selection;
  }

  // ── Genre vocabulary ──────────────────────────────────────────────────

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
          source.textContent = `${data.genres} genres, ${data.moods} moods, ${data.countries} countries, `
            + `${data.regions} regions — from ${data.is_override ? 'your edited copy' : 'the shipped default'} (${data.source_path})`;
        }
        setGenreVocabStatus('Loaded', 'success');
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
        showToast('Genre Vocabulary', `Saved ${body.genres} genres and ${body.moods} moods.`, 'success');
        loadGenreVocabulary();
      } else {
        setGenreVocabStatus('Not saved — see the problems above', 'error');
      }
    })
    .catch(e => {
      setGenreVocabStatus('Save failed: ' + e.message, 'error');
      showToast('Error', 'Could not save the vocabulary: ' + e.message, 'error');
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
        showToast('Genre Vocabulary', 'Reset to the shipped default.', 'success');
        loadGenreVocabulary();
      })
      .catch(e => showToast('Error', 'Could not reset the vocabulary: ' + e.message, 'error'));
  }

  // ── Init ──────────────────────────────────────────────────────────────

  /* Nested playlist settings: a `.setting-subgroup` carries
     `data-playlists-depends-on="<parent input id>"`. When that switch is off the
     group is greyed out and cannot be edited, so a child cannot be configured
     while the thing it configures is disabled. The group stays VISIBLE (nothing
     appears to vanish); only interaction is blocked. */
  function initPlaylistDependentGroups() {
    document.querySelectorAll('[data-playlists-depends-on]').forEach(function (group) {
      const parentId = group.getAttribute('data-playlists-depends-on');
      const parent = document.getElementById(parentId);
      if (!parent) return;
      const apply = function () {
        group.classList.toggle('is-disabled', !parent.checked);
      };
      parent.addEventListener('change', apply);
      apply();
    });
  }

  /* ══════════════════════════════════════════════════════════════════════════
     Config page-wide polish.

     Three behaviours, all additive — no existing id, class or payload key is
     touched, so the collector contract is unchanged:

     1. FIND A SETTING — filters the settings in the ACTIVE tab by label,
        description/help text and placeholder. Cards with no match are hidden;
        section headings that lose every card are hidden too. Escape clears.

     2. CHANGED FROM DEFAULT — any input whose value differs from the
        `placeholder`, which is the documented default on this page, is marked
        and gets a per-field reset arrow. A count appears in the save bar. This
        is what makes an unexpected 200-vs-150 visible without opening every
        card.

     3. UNSAVED CHANGES — the sticky save bar announces how many fields differ
        from what was loaded, so saving is never a guess. Reset on success.
     ══════════════════════════════════════════════════════════════════════════ */
  /* ══════════════════════════════════════════════════════════════════════════
     Config page-wide polish. Additive: no existing id, class or payload key is
     touched, so the collector contract is unchanged.

     TWO SEPARATE BASELINES — do not conflate them:

       SHIPPED DEFAULT (`placeholder` for number/text, `defaultChecked` for
       switches, the `selected` option for selects)  → `.config-field-changed`,
       an amber outline plus a per-field "reset to default" arrow. This is what
       makes a Great-Covers-Max of 200-vs-150 visible without opening the card.

       LOADED SNAPSHOT (whatever the page rendered, i.e. config.yaml) →
       `.config-field-dirty`, counted by the sticky save bar so saving is never
       a guess. A customised install is therefore NOT permanently "unsaved".

     Plus "Find a setting": filters the settings in the ACTIVE tab by label,
     help text and placeholder; section headings that lose every card hide too.
     ══════════════════════════════════════════════════════════════════════════ */
  // ``dataset`` keys are the camelCased form of the attribute name, and assigning
  // a key containing '-' throws (it is a DOMStringMap, not a plain object). The
  // hyphenated string was used as the key here, which threw a SyntaxError from
  // snapshotConfigLoadedValues() — inside the DOMContentLoaded listener, BEFORE
  // every preview button was bound, so all three Preview buttons were dead.
  const CFG_DEFAULT_ATTR = 'configDefault';   // data-config-default
  const CFG_LOADED_ATTR = 'configLoaded';     // data-config-loaded

  function configFieldCurrent(el) {
    if (el.type === 'checkbox') return el.checked ? '1' : '0';
    return el.value;
  }

  function configShippedDefault(el) {
    let def = '';
    if (el.tagName === 'SELECT') {
      const opt = el.querySelector('option[selected]') || el.options[0];
      def = opt ? opt.value : '';
    } else if (el.type === 'checkbox') {
      def = el.defaultChecked ? '1' : '0';
    } else {
      def = el.getAttribute('placeholder') || '';
    }
    if (el.dataset) el.dataset[CFG_DEFAULT_ATTR] = def;
    return def;
  }

  function configNumbersEqual(a, b) {
    const na = parseFloat(a);
    const nb = parseFloat(b);
    if (!Number.isNaN(na) && !Number.isNaN(nb) && String(a).trim() !== '' && String(b).trim() !== '') {
      return na === nb;
    }
    return String(a) === String(b);
  }

  /* Snapshot what the page rendered. Called once, before any interaction, so
     "dirty" means "I changed this", not "my config differs from the default". */
  function snapshotConfigLoadedValues() {
    document.querySelectorAll('#configForm input[id], #configForm select[id], #configForm textarea[id]')
      .forEach(function (el) {
        if (!el.dataset) return;
        if (el.dataset[CFG_LOADED_ATTR] === undefined) {
          el.dataset[CFG_LOADED_ATTR] = configFieldCurrent(el);
        }
      });
  }

  function markConfigField(el) {
    // The nearest card/row gives us a box to outline and hang the reset arrow on.
    const field = el.closest('.input-card, .setting-card, .mb-3') || el.parentElement;
    if (!field) return;

    const shipped = configShippedDefault(el);
    const hasDefault = shipped !== '' || el.type === 'checkbox';
    const current = configFieldCurrent(el);

    const differs = hasDefault && !configNumbersEqual(current, shipped);
    field.classList.toggle('config-field-changed', differs);

    let reset = field.querySelector('.config-field-reset');
    if (differs && !reset) {
      reset = document.createElement('button');
      reset.type = 'button';
      reset.className = 'btn btn-link btn-sm config-field-reset p-0';
      reset.title = 'Reset to the shipped default';
      reset.setAttribute('aria-label', 'Reset this field to the shipped default');
      reset.innerHTML = '<i class="bi bi-arrow-counterclockwise"></i>';
      reset.addEventListener('click', function () {
        if (el.type === 'checkbox') {
          el.checked = shipped === '1';
        } else {
          el.value = shipped;
        }
        el.dispatchEvent(new Event('change', { bubbles: true }));
      });
      field.appendChild(reset);
    } else if (!differs && reset) {
      reset.remove();
    }

    const loaded = el.dataset ? el.dataset[CFG_LOADED_ATTR] : undefined;
    const isDirty = loaded !== undefined && !configNumbersEqual(current, loaded);
    field.classList.toggle('config-field-dirty', isDirty);
  }

  function refreshConfigDirtyState() {
    document.querySelectorAll('#configForm input[id], #configForm select[id], #configForm textarea[id]')
      .forEach(markConfigField);
    // Count from the DOM: markConfigField CLEARS a marker it no longer warrants.
    const dirty = document.querySelectorAll('#configForm .config-field-dirty').length;

    const bar = document.getElementById('configUnsavedState');
    const text = document.getElementById('configUnsavedText');
    if (bar && text) {
      bar.classList.toggle('d-none', dirty === 0);
      text.textContent = dirty === 0
        ? ''
        : dirty + (dirty === 1 ? ' unsaved change' : ' unsaved changes') + ' — save to apply.';
    }
    return dirty;
  }

  function initConfigDirtyTracking() {
    const form = document.getElementById('configForm');
    if (!form) return;
    snapshotConfigLoadedValues();
    const update = function (ev) {
      if (ev && ev.target && ev.target.id) markConfigField(ev.target);
      refreshConfigDirtyState();
    };
    form.addEventListener('change', update);
    form.addEventListener('input', update);
    refreshConfigDirtyState();
  }

  /* ── Find a setting ─────────────────────────────────────────────────────── */
  function initConfigSettingsSearch() {
    const box = document.getElementById('configSettingsSearch');
    if (!box) return;
    const state = document.getElementById('configSettingsSearchState');

    const apply = function () {
      const q = box.value.trim().toLowerCase();
      const pane = document.querySelector('#configTabsContent .tab-pane.active');
      if (!pane) return;

      if (!q) {
        pane.querySelectorAll('.config-search-hidden').forEach(function (c) {
          c.classList.remove('config-search-hidden');
        });
        if (state) { state.classList.add('d-none'); state.textContent = ''; }
        return;
      }

      let shown = 0;
      pane.querySelectorAll('.setting-card, .input-card').forEach(function (row) {
        const hit = (row.textContent || '').toLowerCase().indexOf(q) !== -1;
        row.classList.toggle('config-search-hidden', !hit);
        if (hit) shown += 1;
      });
      // Hide a section heading whose cards all vanished.
      pane.querySelectorAll('h6').forEach(function (h) {
        let n = h.nextElementSibling;
        let any = false;
        while (n && n.tagName !== 'H6') {
          if (n.matches('.setting-card, .input-card, .thresholds-grid')) {
            const hidden = n.classList.contains('config-search-hidden');
            const kidsHidden = n.querySelectorAll('.config-search-hidden').length;
            if (!hidden && kidsHidden === 0) { any = true; break; }
          }
          n = n.nextElementSibling;
        }
        h.classList.toggle('config-search-hidden', !any);
      });
      if (state) {
        state.classList.remove('d-none');
        state.textContent = shown === 0
          ? 'No settings match in this tab.'
          : shown + (shown === 1 ? ' setting shown' : ' settings shown');
      }
    };

    box.addEventListener('input', apply);
    box.addEventListener('keydown', function (e) {
      if (e.key === 'Escape') { box.value = ''; apply(); }
    });
    apply();
  }

  /* ── Genre Vocabulary table view ──────────────────────────────────────────
     The textarea stays the storage format; this renders the SAME text into a
     searchable table so 224 entries can be browsed by id/display/parent/alias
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

  function initConfigPagePolish() {
    initConfigDirtyTracking();
    initConfigSettingsSearch();
    initGenreVocabularyViews();
    const mixedRipBtn = document.getElementById('mixed_rip_audit_btn');
    if (mixedRipBtn) mixedRipBtn.addEventListener('click', runMixedRipAudit);
  }

  document.addEventListener('DOMContentLoaded', function () {
    initPlaylistDependentGroups();
    initConfigPagePolish();
    if (document.getElementById('stripKeywordsList')) {
      initializeStripKeywords();
    }
    if (document.getElementById('upcomingSourcesList')) {
      initUpcomingSourcesUI();
    }
    if (document.getElementById('downloads_file_name_format')) {
      updateFileNameFormatPreview();
    }
    if (document.getElementById('btn-essentia-download')) {
      // Reflect the install state on load (hide/enable the download button
      // when models are already present).
      pollEssentiaDownloadStatus();
    }
    const healPreview = document.getElementById('downloads_heal_preview');
    if (healPreview) healPreview.addEventListener('click', () => runMetadataHeal(true));
    const healRun = document.getElementById('downloads_heal_run');
    if (healRun) healRun.addEventListener('click', () => runMetadataHeal(false));
    const ssPrepare = document.getElementById('safe_shutdown_prepare');
    if (ssPrepare) {
      ssPrepare.addEventListener('click', prepareSafeShutdown);
      // Reflect the CURRENT quiesced state on load — landing on the page and
      // seeing a stale "not checked" box would hide that the app is dormant.
      getSafeShutdownStatus();
    }
    const ssCancel = document.getElementById('safe_shutdown_cancel');
    if (ssCancel) ssCancel.addEventListener('click', cancelSafeShutdown);
    const ssRefresh = document.getElementById('safe_shutdown_refresh');
    if (ssRefresh) ssRefresh.addEventListener('click', getSafeShutdownStatus);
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
    const resyncPreview = document.getElementById('star_resync_preview_btn');
    if (resyncPreview) resyncPreview.addEventListener('click', () => runStarResync(true));
    const resyncApply = document.getElementById('star_resync_apply_btn');
    if (resyncApply) resyncApply.addEventListener('click', () => runStarResync(false));
    // A re-rate started from another tab (or still running from before a reload)
    // keeps reporting into this card: resume polling rather than showing an idle
    // Apply button. ``silent`` keeps a finished row from announcing itself.
    if (resyncApply && document.getElementById('star_resync_output')) {
      pollStarResync(true);
    }
    const popularityExportBtn = document.getElementById('popularity_export_start_btn');
    if (popularityExportBtn) popularityExportBtn.addEventListener('click', runPopularityExport);
    if (popularityExportBtn) loadPopularityExportLatest();
    const genreResyncPreview = document.getElementById('genre_resync_preview_btn');
    if (genreResyncPreview) genreResyncPreview.addEventListener('click', () => runGenreResync(true));
    const genreResyncApply = document.getElementById('genre_resync_apply_btn');
    if (genreResyncApply) genreResyncApply.addEventListener('click', () => runGenreResync(false));
    // Genre → Playlist Resync (Playlists tab): two steps, apply runs in the
    // background and reports into this card AND the dashboard.
    const gpPreview = document.getElementById('genre_playlist_resync_preview_btn');
    if (gpPreview) gpPreview.addEventListener('click', runGenrePlaylistPreview);
    const gpApply = document.getElementById('genre_playlist_resync_apply_btn');
    if (gpApply) gpApply.addEventListener('click', runGenrePlaylistApply);
    // A job started from another tab (or still running from before a reload)
    // keeps reporting into this card: resume polling rather than showing an
    // idle button.
    if (gpApply && document.getElementById('genre_playlist_resync_state')) {
      pollGenrePlaylistResync(true);
    }
    // A PREVIEW started from another tab (or still running from before a
    // reload) keeps reporting into this card too — it has its own progress row.
    if (gpPreview && document.getElementById('genre_playlist_resync_state')) {
      pollGenrePlaylistPreview(true);
    }
    if (document.getElementById('excludedArtistsList')) {
      loadExcludedArtists();
    }
    getRetrySchedulerStatus();
  });

  global.config = {
    buildConfigObject,
    saveConfig,
    validateNumericBounds,
    summarizeChangedSections,
  };

  // Globals for the inline onclick / onchange handlers in config.html.
  global.saveConfig = saveConfig;
  global.saveRawYaml = saveRawYaml;
  global.setActiveUserContext = setActiveUserContext;
  global.addStripKeyword = addStripKeyword;
  global.removeKeywordBadge = removeKeywordBadge;
  global.resetStripKeywords = resetStripKeywords;
  global.updateFileNameFormatPreview = updateFileNameFormatPreview;
  global.runMetadataHeal = runMetadataHeal;
  global.syncRatingsNow = syncRatingsNow;
  global.toggleSyncRatingsToAllUsers = toggleSyncRatingsToAllUsers;
  global.addNewUser = addNewUser;
  global.removeUser = removeUser;
  global.updateUserTitle = updateUserTitle;
  global.toggleEssentiaGenreSettings = toggleEssentiaGenreSettings;
  global.startEssentiaDownload = startEssentiaDownload;
  global.getRetrySchedulerStatus = getRetrySchedulerStatus;
  global.startRetryScheduler = startRetryScheduler;
  global.stopRetryScheduler = stopRetryScheduler;
  global.toggleUpcomingSourceEnabled = toggleUpcomingSourceEnabled;
  global.editUpcomingSource = editUpcomingSource;
  global.saveUpcomingSourceEdit = saveUpcomingSourceEdit;
  global.removeUpcomingSource = removeUpcomingSource;
  global.toggleAddUpcomingSourceForm = toggleAddUpcomingSourceForm;
  global.addUpcomingSource = addUpcomingSource;
  global.renderUpcomingSourcesList = renderUpcomingSourcesList;
  global.addExcludedArtist = addExcludedArtist;
  global.removeExcludedArtist = removeExcludedArtist;
  global.loadExcludedArtists = loadExcludedArtists;
})(window);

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
      + (g.would_change != null ? g.would_change : (g.changed || 0))
      + ' of ' + (g.tracks || 0) + ' track(s) would have their genres changed'
      + (g.held_back ? ' (' + g.changed + ' would apply, ' + g.held_back + ' held for review)' : '') + '. '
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

document.addEventListener('DOMContentLoaded', function () {
    const gpPreview = document.getElementById('genre_playlist_resync_preview_btn');
    if (gpPreview) gpPreview.addEventListener('click', runGenrePlaylistPreview);
    const gpApply = document.getElementById('genre_playlist_resync_apply_btn');
    if (gpApply) gpApply.addEventListener('click', runGenrePlaylistApply);
    // Resume polling for jobs started from another tab / before a reload.
    if (gpApply && document.getElementById('genre_playlist_resync_state')) {
      pollGenrePlaylistResync(true);
    }
    if (gpPreview && document.getElementById('genre_playlist_resync_state')) {
      pollGenrePlaylistPreview(true);
    }
  });
})();

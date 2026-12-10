/* ==========================================================================
   Config page → Album-first Genre Dry Run.

   Runs tools/album_first_dry_run.py through the server (a background job) and
   renders its stdout. READ-ONLY: the tool writes nothing, so there is no
   preview/apply confirmation — the output is just a report.

   The endpoint returns 202 and the report arrives on the status poll; a large
   library takes minutes, which is far past a reverse proxy's origin timeout.
   ========================================================================== */
(function () {
  'use strict';

  function els() {
    return {
      btn: document.getElementById('album_first_dry_run_btn'),
      state: document.getElementById('album_first_dry_run_state'),
      out: document.getElementById('album_first_dry_run_output'),
    };
  }

  function setState(text) {
    const { state } = els();
    if (state) state.textContent = text || '';
  }

  function setOutput(text) {
    const { out } = els();
    if (out) out.textContent = text || '';
  }

  async function pollDryRun(silent) {
    const { btn } = els();
    try {
      const resp = await fetch('/api/genres/album-first-dry-run/status', { cache: 'no-store' });
      const ctype = resp.headers.get('Content-Type') || '';
      if (!ctype.includes('application/json')) {
        if (!silent) setState('Status unavailable');
        if (btn) btn.disabled = false;
        return;
      }
      const data = await resp.json();
      if (!data || data.ok === false) {
        if (!silent) setState('');
        if (btn) btn.disabled = false;
        return;
      }

      if (data.is_running) {
        const pct = Math.round(Number(data.percent_complete || 0));
        setState((data.current_stage || 'Running')
          + (pct ? ' · ' + pct + '%' : '')
          + (data.current_item ? ' · ' + data.current_item : ''));
        if (btn) btn.disabled = true;
        setTimeout(function () { pollDryRun(false); }, 1500);
        return;
      }

      if (btn) btn.disabled = false;

      if (data.status === 'failed') {
        setState('Failed');
        setOutput(data.dry_run_report || data.error || 'Dry run failed — see the logs.');
        return;
      }

      const report = data.dry_run_report;
      if (report) {
        // Restoring on page load is deliberate: the report is the useful
        // artefact and navigating away should not throw it out.
        setState('Report ready' + (data.last_updated ? ' · ' + new Date(data.last_updated).toLocaleString() : ''));
        setOutput(report);
        return;
      }

      if (!silent) setState('');
    } catch (_err) {
      if (btn) btn.disabled = false;
      if (!silent) setState('');
    }
  }

  async function runDryRun() {
    const { btn } = els();
    if (btn) btn.disabled = true;
    setState('Starting…');
    setOutput('');

    try {
      const resp = await fetch('/api/genres/album-first-dry-run', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: '{}',
      });
      const ctype = resp.headers.get('Content-Type') || '';
      if (!ctype.includes('application/json')) {
        setState('The server did not return JSON (HTTP ' + resp.status + ')');
        if (btn) btn.disabled = false;
        return;
      }
      const data = await resp.json();
      if (!resp.ok || data.ok === false) {
        const already = resp.status === 409;
        setState(already ? 'Already running' : 'Failed to start');
        setOutput(data.error || ('HTTP ' + resp.status));
        if (btn) btn.disabled = false;
        if (already) pollDryRun(false);
        return;
      }
      pollDryRun(false);
    } catch (err) {
      setState('Failed to start');
      setOutput(String(err));
      if (btn) btn.disabled = false;
    }
  }

  document.addEventListener('DOMContentLoaded', function () {
    const { btn } = els();
    if (!btn) return;
    btn.addEventListener('click', runDryRun);
    // Resume/restore a run that was started before this page was opened.
    pollDryRun(true);
  });
})();

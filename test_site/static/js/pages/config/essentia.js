/* ==========================================================================
   Config page → Essentia model download card.

   Extracted from config.js. The card owns a bounded poll of the download job
   and the genre-panel toggle; it does not read or write the config form, so it
   needs nothing from the collector.
   ========================================================================== */

(function () {
  'use strict';

  const ESSENTIA_POLL_MS = 2000;
  const ESSENTIA_MAX_POLLS = 600;      // ~20 minutes
  let essentiaPoller = null;

  function toast(title, message, type) {
    if (typeof window.showToast === 'function') {
      window.showToast(title, message, type);
    }
  }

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

    await window.buttonState.withBusy(btn, 'Starting…', async () => {
      try {
        const data = await window.api.postJson('/api/essentia/download-models', {});
        if (data.status === 'already_running') {
          essentiaSetStatusText('Download already in progress…');
          document.getElementById('essentia-download-status')?.classList.remove('d-none');
        }
      } catch (error) {
        toast('Error', 'Could not start Essentia download: ' + error.message, 'error');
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

    essentiaPoller = window.poller.create({
      interval: ESSENTIA_POLL_MS,
      maxAttempts: ESSENTIA_MAX_POLLS,
      pauseWhenHidden: false,   // a model download must finish unattended
      onTick: async (ctx) => {
        const data = await window.api.getJson('/api/essentia/download-status');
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

  document.addEventListener('DOMContentLoaded', function () {
    if (document.getElementById('btn-essentia-download')) {
      // Reflect the install state on load (hide/enable the download button
      // when models are already present).
      pollEssentiaDownloadStatus();
    }
  });

  window.toggleEssentiaGenreSettings = toggleEssentiaGenreSettings;
  window.startEssentiaDownload = startEssentiaDownload;
  window.pollEssentiaDownloadStatus = pollEssentiaDownloadStatus;
})();

/* ==========================================================================
   Config page → Download Retry Scheduler card.

   Extracted from config.js. Status rendering and the start/stop actions only
   touch the scheduler panel, not the config form.
   ========================================================================== */

(function () {
  'use strict';

  function toast(title, message, type) {
    if (typeof window.showToast === 'function') {
      window.showToast(title, message, type);
    }
  }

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
      data = await window.api.getJson('/api/downloads/scheduler/status');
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

    await window.buttonState.withBusy(btn, 'Starting…', async () => {
      try {
        const data = await window.api.postJson('/api/downloads/scheduler/start', {});
        if (!data.success) {
          toast('Error', data.error || 'Failed to start scheduler', 'error');
          return;
        }
        toast('Success', 'Retry scheduler started', 'success');
      } catch (error) {
        toast('Error', 'Network error: ' + error.message, 'error');
      }
    });

    setTimeout(getRetrySchedulerStatus, 500);
  }

  async function stopRetryScheduler() {
    const btn = document.getElementById('stopSchedulerBtn');

    await window.buttonState.withBusy(btn, 'Stopping…', async () => {
      try {
        const data = await window.api.postJson('/api/downloads/scheduler/stop', {});
        if (!data.success) {
          toast('Error', data.error || 'Failed to stop scheduler', 'error');
          return;
        }
        toast('Warning', 'Retry scheduler stopped', 'warning');
      } catch (error) {
        toast('Error', 'Network error: ' + error.message, 'error');
      }
    });

    setTimeout(getRetrySchedulerStatus, 500);
  }

  document.addEventListener('DOMContentLoaded', function () {
    getRetrySchedulerStatus();
  });

  window.getRetrySchedulerStatus = getRetrySchedulerStatus;
  window.startRetryScheduler = startRetryScheduler;
  window.stopRetryScheduler = stopRetryScheduler;
})();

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

  // ── Ratings sync ──────────────────────────────────────────────────────

  async function syncRatingsNow() {
    const btn = document.getElementById('syncRatingsNowBtn');
    if (!btn) return;

    return window.buttonState.withBusy(btn, 'Syncing…', async () => {
      try {
        const data = await window.api.postJson('/api/navidrome/ratings/sync-now', {});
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
      const data = await window.api.postJson('/api/features/update', {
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

window.syncRatingsNow = syncRatingsNow;
  window.toggleSyncRatingsToAllUsers = toggleSyncRatingsToAllUsers;
})();

/**
 * Dashboard "Listening Now" card.
 *
 * Reads Navidrome's now-playing entries and shared play queue. The queue is
 * deliberately read-only here: it is owned by whichever client the user is
 * actually playing from, and writing it from a dashboard would move the queue
 * under that client's feet.
 */
(function () {
  'use strict';

  const root = document.getElementById('navidromeActivityCard');
  if (!root) return;

  const nowEl = document.getElementById('navidromeNowPlaying');
  const queueEl = document.getElementById('navidromePlayQueue');
  const refreshBtn = document.getElementById('navidromeActivityRefresh');
  const api = global.api;

  function label(entry) {
    const title = (entry && entry.title) || 'Unknown track';
    const artist = (entry && entry.artist) || '';
    return artist ? `${title} — ${artist}` : title;
  }

  function renderNowPlaying(entries) {
    if (!nowEl) return;
    nowEl.textContent = '';
    if (!entries || !entries.length) {
      nowEl.className = 'text-muted small';
      nowEl.textContent = 'Nothing playing on Navidrome.';
      return;
    }
    nowEl.className = 'small';
    entries.slice(0, 4).forEach((entry) => {
      const row = document.createElement('div');
      row.className = 'text-truncate';
      row.textContent = label(entry);
      const player = entry && entry.playerName ? ` · ${entry.playerName}` : '';
      if (player) {
        const hint = document.createElement('span');
        hint.className = 'text-muted';
        hint.textContent = player;
        row.appendChild(hint);
      }
      nowEl.appendChild(row);
    });
  }

  function renderQueue(queue) {
    if (!queueEl) return;
    queueEl.textContent = '';
    const entries = (queue && queue.entry) || [];
    if (!entries.length) {
      queueEl.className = 'border-top border-secondary mt-2 pt-2 small text-muted';
      queueEl.textContent = 'No shared play queue.';
      return;
    }
    queueEl.className = 'border-top border-secondary mt-2 pt-2 small';
    // Subsonic's `current` is a song ID string, not an index.
    const current = entries.find((entry) => String(entry.id) === String(queue.current));
    const line = document.createElement('div');
    line.className = 'text-truncate';
    line.textContent = current
      ? `Queue: ${entries.length} tracks · ${label(current)}`
      : `Queue: ${entries.length} tracks`;
    queueEl.appendChild(line);
  }

  async function refresh() {
    try {
      const data = await api.getJson('/api/navidrome/now-playing');
      renderNowPlaying(data && data.entries);
    } catch (_error) {
      renderNowPlaying([]);
    }
    try {
      const data = await api.getJson('/api/navidrome/play-queue');
      renderQueue(data && data.queue);
    } catch (_error) {
      renderQueue(null);
    }
  }

  if (refreshBtn) {
    refreshBtn.addEventListener('click', refresh);
  }
  refresh();
  window.setInterval(refresh, 30000);
})();

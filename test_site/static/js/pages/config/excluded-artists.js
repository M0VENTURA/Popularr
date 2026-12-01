/* ==========================================================================
   Config page → Excluded playlist artists.

   Extracted from config.js. The collector reads the list through
   window.getExcludedArtistsForSave(); the module owns the badges and edits.
   ========================================================================== */

(function () {
  'use strict';

  let configExcludedArtists = [];

  function esc(value) {
    return (window.escapeHtml || ((v) => String(v == null ? '' : v)))(value);
  }

  function toast(title, message, type) {
    if (typeof window.showToast === 'function') {
      window.showToast(title, message, type);
    }
  }

  function normaliseExcludedArtist(name) {
    return String(name || '').trim().toLowerCase();
  }

  function loadExcludedArtists() {
    const playlists = (window.pageConfig && window.pageConfig.playlists) || {};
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
      toast('Warning', 'Please enter an artist name', 'warning');
      return;
    }
    const key = normaliseExcludedArtist(name);
    if (configExcludedArtists.some((a) => normaliseExcludedArtist(a) === key)) {
      toast('Warning', 'This artist is already excluded', 'warning');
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

  function getExcludedArtistsForSave() {
    return [...configExcludedArtists];
  }

  document.addEventListener('DOMContentLoaded', function () {
    if (document.getElementById('excludedArtistsList')) {
      loadExcludedArtists();
    }
  });

  window.addExcludedArtist = addExcludedArtist;
  window.removeExcludedArtist = removeExcludedArtist;
  window.loadExcludedArtists = loadExcludedArtists;
  window.getExcludedArtistsForSave = getExcludedArtistsForSave;
})();

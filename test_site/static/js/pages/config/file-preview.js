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

document.addEventListener('DOMContentLoaded', function () {
    if (document.getElementById('downloads_file_name_format')) {
      updateFileNameFormatPreview();
    }
  });

  window.updateFileNameFormatPreview = updateFileNameFormatPreview;
})();

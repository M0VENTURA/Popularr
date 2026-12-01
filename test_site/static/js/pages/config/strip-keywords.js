/* ==========================================================================
   Config page → Search-filter (strip) keywords.

   Extracted from config.js. The collector reads the badges straight from the
   DOM (`#stripKeywordsList .badge`), so this module only edits that list.
   ========================================================================== */

(function () {
  'use strict';

  function esc(value) {
    return (window.escapeHtml || ((v) => String(v == null ? '' : v)))(value);
  }

  function toast(title, message, type) {
    if (typeof window.showToast === 'function') {
      window.showToast(title, message, type);
    }
  }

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

  function initializeStripKeywords() {
    const config = window.pageConfig || {};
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
      toast('Error', 'Please enter a keyword', 'warning');
      return;
    }
    const existingKeywords = Array.from(document.querySelectorAll('#stripKeywordsList .badge'))
      .map((el) => {
        const text = el.textContent.trim();
        return text.substring(0, text.length - 1).trim();
      });
    if (existingKeywords.map((k) => k.toLowerCase()).includes(keyword.toLowerCase())) {
      toast('Warning', 'This keyword already exists', 'warning');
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
    toast('Success', 'Keywords reset to defaults', 'success');
  }

  document.addEventListener('keydown', function (e) {
    if (e.key === 'Enter' && document.activeElement && document.activeElement.id === 'newKeywordInput') {
      e.preventDefault();
      addStripKeyword();
    }
  });

  document.addEventListener('DOMContentLoaded', function () {
    if (document.getElementById('stripKeywordsList')) {
      initializeStripKeywords();
    }
  });

  window.initializeStripKeywords = initializeStripKeywords;
  window.addKeywordBadge = addKeywordBadge;
  window.removeKeywordBadge = removeKeywordBadge;
  window.addStripKeyword = addStripKeyword;
  window.resetStripKeywords = resetStripKeywords;
})();

/* ==========================================================================
   static/js/ui/scan-modal.js
   The shared scan sheet (components/_scan_modal.html).

   Requires: utils/api.js, ui/toast.js (all loaded globally by base.html).
   Optionally: ui/button-state.js, services/scan-preflight.js.

   Public API (window.ScanModal):
     ScanModal.open({ scope, label, artist, album })
     ScanModal.close()
     ScanModal.TYPES        the seven scan types, in display order

   ── WHY THIS EXISTS ───────────────────────────────────────────────────────
   Three UIs answered one question. The dashboard had a tabbed engine panel
   with a type <select>; the artist and album pages had an inline <select> and
   a Force checkbox in a form. Each grew its own idea of what "Full" means and
   which options it accepted — and the Restart checkbox on two of them was read
   by no route at all, so it did nothing wherever it appeared.

   One sheet, one list of types, one dispatch table.

   ── THE DISPATCH TABLE IS THE CONTRACT ────────────────────────────────────
   `TYPES` drives both the radio list AND the run. A type cannot appear in the
   UI without a `run` (it would be a button that does nothing) and cannot have
   a `run` without appearing (it would be unreachable) — the two halves cannot
   drift because they are the same array.

   ── SCOPES ────────────────────────────────────────────────────────────────
   `scope` decides WHERE a type is dispatched. Only `library` is wired: it is
   the dashboard's, and all three of its endpoint families already exist and
   are already used by the dashboard's own buttons. `artist` and `album` are
   declared so the component can be included there next, and calling them
   reports that rather than silently doing nothing.
   ========================================================================== */
(function (global) {
  'use strict';

  const SHEET_ID = 'scanSheet';
  let _scope = 'library';
  let _context = {};

  /**
   * The seven scan types.
   *
   * `family` picks the ENDPOINT rather than the type name deciding it inline,
   * because the three families take genuinely different payloads:
   *
   *   popularity  POST /api/popularity/run   {mode, force, restart}
   *               The only family that honours BOTH options, and the reason
   *               Restart works in this sheet at all.
   *   navidrome   POST /api/navidrome/import {mode: 'force'|'all'}
   *               Its own "force" is a FULL RE-IMPORT, not "ignore the skip
   *               window" — a different question, which is why Force maps to
   *               `mode` here rather than being passed through.
   *   essentia    POST /api/essentia/run     {}
   *               Takes no options; the sheet hides what it cannot honour by
   *               simply not reading them.
   *
   * `mode` is the value `/api/popularity/run` expects. `all` is the whole
   * pipeline; the rest run one stage.
   */
  const TYPES = [
    {
      id: 'full', label: 'Full Scan', recommended: true, family: 'popularity', mode: 'all',
      desc: 'Every stage for every artist: Navidrome import, metadata, popularity, singles, cover detection and file tags. For stale provider data only, choose Popularity + Force instead.',
    },
    {
      id: 'navidrome', label: 'Navidrome', family: 'navidrome',
      /*
        ⚠️ THIS DESCRIPTION USED TO PROMISE THE OPPOSITE.

        It read "Re-import rows from Navidrome only — no external API calls and
        no scoring." The import makes NO such promise: it triggers a Navidrome
        LIBRARY RESCAN and waits for it (up to 30 min) before reading a single
        row, because importing before Navidrome has re-read its files returns
        stale rows whose upsert overwrites metadata just saved. The wording is
        now the truth rather than the intent.

        That wait is why this type can appear to "do nothing" on a large
        library: it is waiting for Navidrome, not idling. Said plainly here so
        the user is not left watching a spinner with no explanation.
      */
      desc: 'Import Navidrome\u2019s rows into Popularr. Rescans the Navidrome library first and waits for that scan to finish, so recently edited files are not imported stale.',
    },
    {
      id: 'popularity', label: 'Popularity', family: 'popularity', mode: 'popularity',
      desc: 'Recompute scores from Last.fm / ListenBrainz and re-rate. Tick Force to re-fetch provider data when ListenBrainz is stale. Skips metadata, singles and cover detection.',
    },
    {
      id: 'metadata', label: 'Metadata', family: 'popularity', mode: 'metadata',
      desc: 'MusicBrainz / Discogs enrichment, genres and file tags.',
    },
    {
      id: 'singles', label: 'Singles', family: 'popularity', mode: 'singles',
      desc: 'Single / EP verdicts. A verdict that is still fresh is reused rather than re-fetched.',
    },
    {
      id: 'finalise', label: 'Finalise', family: 'popularity', mode: 'finalise',
      desc: 'Database only: uses existing data and fills only missing values. Unchanged albums inside their skip windows may be skipped; it does not run metadata or Essentia.',
    },
    {
      id: 'essentia', label: 'Essentia', family: 'essentia',
      desc: 'Analyse audio with Essentia to derive mood and audio features.',
    },
  ];

  const DEFAULT_TYPE = 'full';

  /**
   * Advanced FULL-scan stage switches. A TICKED box means "force this stage";
   * an UNTICKED box means "fill it only if missing, otherwise reuse stored
   * data". The payload carries the positive `force_*` flags plus a
   * `stage_selection` marker so the server knows the per-stage intent exists.
   */
  const STAGE_OPTIONS = [
    { id: 'scanStagePopularity', field: 'force_popularity' },
    { id: 'scanStageSingles', field: 'force_singles' },
    { id: 'scanStageCovers', field: 'force_covers' },
    { id: 'scanStageGenres', field: 'force_genres' },
    { id: 'scanStageEssentia', field: 'force_essentia' },
  ];

  /**
   * Scope → the label, the families it supports, and HOW it dispatches.
   *
   * `submit` is the important field:
   *
   *   'json' (library)  POST a JSON body to the /api/... endpoints. The page
   *                     stays put and the sheet reports the result in place.
   *   'form' (artist/album) POST a real FORM to /scan/<scope>-custom. Those two
   *                     routes read `request.form`, and they REDIRECT back to
   *                     the page with a flash message — so the navigation IS
   *                     the confirmation, and it lands the user on the page that
   *                     then shows the scan running. Exactly what the pages'
   *                     own scan toolbars already do.
   *
   * ⚠️ `families` is the SAME three for every scope, and that is not laziness:
   * `/scan/artist-custom` and `/scan/album-custom` both accept the whole
   * `scan_type` set (full / navidrome / popularity / metadata / singles /
   * finalise / essentia). The LIBRARY endpoints are the ones that cannot be
   * scoped, so the form path is checked before the family branches in `run()`.
   */
  const SCOPES = {
    library: { label: 'Library', families: ['popularity', 'navidrome', 'essentia'], submit: 'json' },
    artist: {
      label: 'Artist',
      families: ['popularity', 'navidrome', 'essentia'],
      submit: 'form',
      action: '/scan/artist-custom',
    },
    album: {
      label: 'Album',
      families: ['popularity', 'navidrome', 'essentia'],
      submit: 'form',
      action: '/scan/album-custom',
    },
  };

  function esc(value) {
    return (global.escapeHtml || ((v) => String(v == null ? '' : v)))(value);
  }

  function runBannerHtml(type, phase) {
    const label = (type && type.label) || 'Scan';
    const checking = phase === 'checking';
    const title = checking
      ? `Checking for running scans — ${label}…`
      : `Starting ${label} — please wait…`;
    const detail = checking
      ? 'Waiting for the pre-flight check to finish.'
      : 'The page will update as soon as the scan is queued.';
    return `<div class="scan-run-banner scan-run-banner-${checking ? 'checking' : 'starting'}">
      <span class="spinner-border spinner-border-sm text-success scan-run-spinner" role="status" aria-hidden="true"></span>
      <span class="min-w-0">
        <span class="scan-run-banner-title">${esc(title)}</span>
        <span class="scan-run-banner-detail">${esc(detail)}</span>
      </span>
    </div>`;
  }

  function showRunBanner(type, phase) {
    const status = el('scanSheetStatus');
    if (!status) return;
    status.innerHTML = runBannerHtml(type, phase);
    status.setAttribute('aria-busy', 'true');
  }

  function clearRunBanner() {
    const status = el('scanSheetStatus');
    if (!status) return;
    status.innerHTML = '';
    status.setAttribute('aria-busy', 'false');
  }

  function setRunBusy(button, label) {
    if (button && global.buttonState && typeof global.buttonState.setBusy === 'function') {
      return global.buttonState.setBusy(button, label);
    }
    if (!button) return function noop() {};
    const originalHtml = button.innerHTML;
    const originalDisabled = button.disabled;
    button.disabled = true;
    button.innerHTML = `<span class="spinner-border spinner-border-sm" role="status" aria-hidden="true"></span> ${esc(label)}`;
    return function restore() {
      button.innerHTML = originalHtml;
      button.disabled = originalDisabled;
    };
  }

  function el(id) {
    return document.getElementById(id);
  }

  function selectedType() {
    const list = el('scanTypeList');
    if (!list) return null;
    const checked = list.querySelector('input[name="scanType"]:checked');
    if (!checked) return null;
    return TYPES.find((t) => t.id === checked.value) || null;
  }

  /**
   * Does the SELECTED type consume a given option?
   *
   * The sheet keeps Force and Restart visible for every type — hiding them
   * would make the list jump around as the selection changes, and a reader
   * cannot compare options across types if the options disappear. Instead the
   * ones a type ignores are DISABLED with a reason, so the control is never a
   * lie: an unchecked, disabled Force on Essentia says "this does not apply",
   * where a hidden one would say nothing.
   */
  function optionApplies(type, option) {
    if (!type) return false;

    if (STAGE_OPTIONS.some((stage) => stage.id === option)) {
      return type.id === 'full';
    }

    // "Missing ListenBrainz data only" scopes the scan to artists with tracks
    // never checked against ListenBrainz. Only a library scan fetches it, and
    // only the two scan types that do (Full Scan and Popularity) honour it.
    if (option === 'missing_lb') {
      if (_scope !== 'library') return false;
      return type.id === 'full' || type.id === 'popularity';
    }

    // ⚠️ RESTART CANNOT FLOW THROUGH THE TARGETED ENDPOINTS.
    //
    // `/scan/artist-custom` and `/scan/album-custom` read `scan_type` and
    // `force` only. The runner they call takes no restart parameter at all
    // (`_build_targeted_popularity_kwargs` has none), so posting it would be
    // read by nobody — the inert control this sheet exists to replace. It is
    // DISABLED with a reason instead, which is what `syncOptionState` renders.
    if (_scope === 'artist' || _scope === 'album') {
      if (option === 'restart') return false;
    }

    if (type.family === 'popularity') return true;   // honours force AND restart
    if (option === 'force' && type.family === 'navidrome') return true;
    return false;
  }

  /**
   * WHY an option is disabled, in the control's own title.
   *
   * "This scan does not use this option" is true but unhelpful for the one case
   * a user will actually question: Restart on an artist or album scan, where it
   * looks like a missing feature rather than a meaningless one.
   */
  function optionReason(type, option) {
    if (!type) return 'Choose a scan type first';
    if (STAGE_OPTIONS.some((stage) => stage.id === option)) {
      return 'Stage choices apply to a Full Scan only';
    }
    if (option === 'missing_lb') {
      if (_scope !== 'library') {
        return 'A library scan chooses which artists are missing the data';
      }
      return 'Only Full Scan and Popularity fetch ListenBrainz data';
    }
    if (option === 'restart' && (_scope === 'artist' || _scope === 'album')) {
      return 'A scan for one artist or album always starts at that target, so '
        + 'there is nothing to restart from. Use a Library scan to restart a '
        + 'whole run.';
    }
    return `${type.label} does not use this option`;
  }

  function renderTypes() {
    const list = el('scanTypeList');
    if (!list) return;

    const allowed = SCOPES[_scope] ? SCOPES[_scope].families : [];
    const runnable = TYPES.filter((t) => allowed.includes(t.family));

    // ⚠️ If a scope supports nothing, say so rather than rendering an empty
    // list with a live Run button. The button is disabled too — a scan sheet
    // that cannot scan should look like it.
    if (!runnable.length) {
      list.innerHTML =
        '<p class="text-muted small mb-0">Scanning from this page is not available yet.</p>';
      syncOptionState();
      return;
    }

    list.innerHTML = runnable.map((t) => `
      <label class="scan-type-option" for="scanType-${esc(t.id)}">
        <input class="form-check-input mt-1" type="radio" name="scanType"
               id="scanType-${esc(t.id)}" value="${esc(t.id)}"
               ${t.id === DEFAULT_TYPE ? 'checked' : ''}>
        <span class="min-w-0">
          <span class="scan-type-label">
            ${esc(t.label)}${t.recommended ? '<span class="scan-type-rec">recommended</span>' : ''}
          </span>
          <span class="scan-type-desc">${esc(t.desc)}</span>
        </span>
      </label>`).join('');

    list.addEventListener('change', syncOptionState);
    syncOptionState();
  }

  /**
   * Enable/disable the advanced options for the SELECTED type.
   *
   * Disabling is not the same as ignoring: the values are still READ on run
   * (the server decides what applies), but a disabled control cannot be
   * ticked, so the sheet never implies an option took effect when it did not.
   */
  function syncOptionState() {
    const type = selectedType();
    const force = el('scanForceOption');
    const restart = el('scanRestartOption');
    const secondary = el('scanSecondaryAction');
    if (!force || !restart) return;

    const forceApplies = optionApplies(type, 'force');
    const restartApplies = optionApplies(type, 'restart');

    force.disabled = !forceApplies;
    restart.disabled = !restartApplies;
    if (!forceApplies) force.checked = false;
    if (!restartApplies) restart.checked = false;

    // Explain WHY a disabled control is disabled, in the control's own title —
    // otherwise it reads as a bug.
    force.closest('.form-check').classList.toggle('opacity-50', !forceApplies);
    restart.closest('.form-check').classList.toggle('opacity-50', !restartApplies);
    force.title = forceApplies ? '' : optionReason(type, 'force');
    restart.title = restartApplies ? '' : optionReason(type, 'restart');

    STAGE_OPTIONS.forEach((stage) => {
      const box = el(stage.id);
      if (!box) return;
      const applies = optionApplies(type, stage.id);
      box.disabled = !applies;
      box.title = applies ? '' : optionReason(type, stage.id);
      const row = box.closest('.form-check');
      if (row) row.classList.toggle('opacity-50', !applies);
    });

    // Missing ListenBrainz data scope belongs to Full Scan and Popularity.
    const missingLb = el('scanMissingLbOnly');
    if (missingLb) {
      const applies = optionApplies(type, 'missing_lb');
      missingLb.disabled = !applies;
      if (!applies) missingLb.checked = false;
      missingLb.title = applies ? '' : optionReason(type, 'missing_lb');
      const row = missingLb.closest('.form-check');
      if (row) row.classList.toggle('opacity-50', !applies);
    }
    const stageGroup = el('scanStageOptions');
    if (stageGroup) {
      stageGroup.classList.toggle('opacity-50', !(type && type.id === 'full'));
    }

    // The Navidrome server rescan belongs to the Navidrome type only — it is a
    // different action from the import (rescan WITHOUT importing), and offering
    // it beside Essentia would imply Essentia talks to Navidrome.
    if (secondary) {
      secondary.classList.toggle('d-none', !(type && type.family === 'navidrome'));
    }
  }

  /**
   * Ask Navidrome to re-read its own files, WITHOUT importing anything.
   *
   * ⚠️ Different endpoint from the Navidrome scan type, and deliberately kept:
   * the dashboard's Navidrome pane was the only place that could reach it, and
   * that pane is now gone. The sheet stays OPEN so it can be used before
   * deciding whether to import.
   *
   * ⚠️ It is NOT true that "neither implies the other". The IMPORT already
   * triggers a Navidrome rescan as its first step and waits for it (see
   * ``run_navidrome_import_scan`` → ``sync_remote_navidrome_before_import``),
   * so this button is the rescan WITHOUT the import — not the only way to get
   * a rescan. Saying otherwise sent the user looking for a rescan that had
   * already happened.
   *
   * GATED like every other start. The dashboard function this replaced
   * (`startNavidromeServerScan`) ran the pre-flight check before its POST, and
   * a server rescan contends for the same Navidrome instance as an import — so
   * dropping the gate here would have quietly removed a guard that existed
   * before the sheet. It asks about THIS action rather than the selected type,
   * because the button sits beside the type list and may be pressed with
   * nothing selected.
   */
  async function triggerNavidromeRescan(full = false) {
    const status = el('scanSheetStatus');
    const button = el(full ? 'scanNavidromeFullRescanBtn' : 'scanNavidromeRescanBtn');
    const withBusy = (global.buttonState && global.buttonState.withBusy)
      ? global.buttonState.withBusy
      : ((_b, _l, fn) => fn());

    if (global.ScanPreflight && !await global.ScanPreflight.confirmIfRunning({
      scanName: 'Navidrome Server Rescan',
    })) return;

    return withBusy(button, 'Triggering…', async () => {
      try {
        const data = await global.api.postJson(
          `/api/navidrome/scan/start${full ? '?full=1' : ''}`,
          {},
        );
        if (status) {
          status.innerHTML = data.success
            ? `<span class="text-success">Navidrome ${full ? 'full ' : ''}rescan triggered.</span>`
            : `<span class="text-danger">${esc(data.error || 'Failed')}</span>`;
        }
      } catch (error) {
        if (status) {
          status.innerHTML = `<span class="text-danger">${esc(error.message)}</span>`;
        }
      }
    });
  }

  /**
   * Submit a scan for ONE artist or album.
   *
   * ⚠️ A real form submit, not a fetch. `/scan/artist-custom` and
   * `/scan/album-custom` read `request.form` and then REDIRECT back to the page
   * with a flash message, so the navigation is the confirmation — and it lands
   * on the page that shows the scan's progress. A fetch would return an opaque
   * redirect and lose the flash.
   *
   * `scan_type` values are the route's own vocabulary (full / navidrome /
   * popularity / metadata / singles / finalise / essentia), which is why the
   * type ids above are spelled to match. `restart` is deliberately NOT sent:
   * the route does not read it (see `optionApplies`).
   */
  function submitTargetedScan(type, force, stages) {
    const scopeMeta = SCOPES[_scope] || {};
    const action = scopeMeta.action;
    if (!action) return;

    const form = document.createElement('form');
    form.method = 'POST';
    form.action = action;
    form.style.display = 'none';

    const add = (name, value) => {
      const input = document.createElement('input');
      input.type = 'hidden';
      input.name = name;
      input.value = value;
      form.appendChild(input);
    };

    add('scan_type', type.id);
    add('artist', _context.artist || '');
    if (_scope === 'album') add('album', _context.album || '');
    if (force) add('force', '1');
    // Album-only opt-in: the server compares the DB stamps with the files'
    // mtimes and skips the rescan when nothing changed.
    if (
      _scope === 'album'
      && el('scanSkipIfUnchanged')
      && el('scanSkipIfUnchanged').checked
    ) {
      add('skip_if_unchanged', '1');
    }
    Object.entries(stages || {}).forEach(([name, enabled]) => {
      if (enabled) add(name, '1');
    });

    document.body.appendChild(form);
    form.submit();
  }

  /**
   * Build the per-stage force flags for the advanced FULL-scan tickboxes.
   *
   * A ticked box means "force this stage"; an unticked box means "run only if
   * data is missing". These controls only apply to Full Scan; every other scan
   * type returns `{}` and keeps its existing behaviour.
   *
   * `stage_selection` tells the server that the absence of a force flag is
   * deliberate (fill-only), rather than an old client that never sent the
   * advanced options at all.
   */
  function stageOptions() {
    const type = selectedType();
    if (!type || type.id !== 'full') return {};
    const payload = { stage_selection: true };
    STAGE_OPTIONS.forEach((stage) => {
      const box = el(stage.id);
      if (box && box.checked) payload[stage.field] = true;
    });
    return payload;
  }

  /** Build and send the run request for the selected type. */
  async function run() {
    const type = selectedType();
    const status = el('scanSheetStatus');
    const button = el('scanSheetRunBtn');
    const scopeMeta = SCOPES[_scope] || SCOPES.library;

    if (!type) {
      if (status) status.innerHTML = '<span class="text-danger">Choose a scan type first.</span>';
      return;
    }
    if (!scopeMeta.families.length) {
      if (status) {
        status.innerHTML =
          '<span class="text-warning">Scanning from this page is not available yet.</span>';
      }
      return;
    }

    // ⚠️ READ THE OPTIONS FIRST. These used to be declared BELOW the targeted
    // branch, which put them in the temporal dead zone: `submitTargetedScan(type,
    // force)` threw `ReferenceError: Cannot access 'force' before
    // initialization` on every artist/album run — before it could submit
    // anything. Declared above because both branches need them.
    const force = !!(el('scanForceOption') || {}).checked;
    const restart = !!(el('scanRestartOption') || {}).checked;
    const missingLbOnly = !!(el('scanMissingLbOnly') || {}).checked
      && optionApplies(type, 'missing_lb');
    const stages = stageOptions();

    // ── Targeted scans dispatch as a FORM, before any family branch ──
    //
    // ⚠️ ORDER MATTERS. The family branches below post to the LIBRARY
    // endpoints (`/api/navidrome/import`, `/api/essentia/run`,
    // `/api/popularity/run`) and `/api/popularity/run` IGNORES `artist`/`album`
    // outright — it calls `run_popularity_mode(mode, force, resume_from)` and
    // never reads the scope. So a targeted scan routed through them would
    // silently scan the WHOLE LIBRARY. The form endpoints are the only ones
    // that honour the scope, so they are checked first.
    if (scopeMeta.submit === 'form') {
      // Show progress immediately: the pre-flight prompt and subsequent form
      // navigation can take a moment, and silence reads as a dead button.
      const restoreButton = setRunBusy(button, 'Starting…');
      showRunBanner(type, 'checking');
      try {
        // The pre-flight gate has to run HERE, not after the form is created:
        // the form submit NAVIGATES, so a gate placed after it could never ask —
        // the page would already be gone.
        if (global.ScanPreflight && !await global.ScanPreflight.confirmIfRunning({
          scanName: type.label,
          scanType: type.id,
        })) {
          restoreButton();
          clearRunBanner();
          return;
        }

        showRunBanner(type, 'starting');
        submitTargetedScan(type, force, stages);
        return;   // the page navigates away; nothing below can run
      } catch (error) {
        restoreButton();
        const message = (error && error.message) || String(error || 'Unknown error');
        if (status) {
          status.innerHTML = `<span class="text-danger">Could not start: ${esc(message)}</span>`;
          status.setAttribute('aria-busy', 'false');
        }
        if (global.toast) global.toast.error('Could not start scan: ' + message);
        return;
      }
    }

    const withBusy = (global.buttonState && global.buttonState.withBusy)
      ? global.buttonState.withBusy
      : ((_b, _l, fn) => fn());

    if (status) status.textContent = '';

    return withBusy(button, 'Starting…', async () => {
      try {
        showRunBanner(type, 'checking');
        // The pre-flight prompt belongs here rather than on the opening button:
        // the user has now committed to a specific type, so "a scan is already
        // running" is a question about THAT scan.
        if (global.ScanPreflight && !await global.ScanPreflight.confirmIfRunning({
          scanName: global.ScanPreflight.label
            ? global.ScanPreflight.label(type.mode || type.id)
            : type.label,
          scanType: type.id,
        })) {
          clearRunBanner();
          return;
        }

        showRunBanner(type, 'starting');

        if (type.family === 'essentia') {
          await global.api.postJson('/api/essentia/run', {});
        } else if (type.family === 'navidrome') {
          // ⚠️ `force` here is a FULL re-import, so it maps to `mode` — passing
          // it as a boolean would be interpreted as nothing at all.
          await global.api.postJson('/api/navidrome/import', {
            mode: force ? 'force' : 'all',
          });
        } else {
          const body = { mode: type.mode || 'all', force, restart, ...stages };
          if (missingLbOnly) body.missing_lb_only = true;
          if (_context.artist) body.artist = _context.artist;
          if (_context.album) body.album = _context.album;

          // ── Resume prompt ───────────────────────────────────────────────
          //
          // ⚠️ This MOVED here from `pages/dashboard.js::runDashboardPopularityScan`
          // when that function was deleted. It is not optional polish: without
          // it, every continuation silently starts from the stored checkpoint
          // with no way to choose, which is the whole reason
          // `/api/scan/resume-options` exists.
          //
          // Only when CONTINUING (`!restart`). Restart means "from the top", so
          // asking which artist to resume from there would contradict the tick
          // the user just made.
          //
          // `resume_from` is honoured by every popularity mode — the load stage
          // skips to that artist — so a metadata/popularity/singles run gets the
          // same choice as a full scan. Null means no checkpoint was ever
          // written, in which case nothing is added to the body.
          if (!restart && global.ScanResumePicker) {
            const choice = await global.ScanResumePicker.chooseResumeArtist();
            if (!choice) return;   // cancelled — do not start
            if (choice.resume_from) body.resume_from = choice.resume_from;
          }

          await global.api.postJson('/api/popularity/run', body);
        }

        if (global.toast) global.toast.success(`${type.label} scan started`);
        close();
      } catch (error) {
        // Stay OPEN on failure: closing would hide the reason, and the user
        // would have to reopen and re-choose the type to retry.
        if (status) {
          status.innerHTML = `<span class="text-danger">Could not start: ${esc(error.message)}</span>`;
        }
        if (global.toast) global.toast.error('Could not start scan: ' + error.message);
      }
    });
  }

  function toggleAdvanced() {
    const options = el('scanAdvancedOptions');
    const toggle = el('scanAdvancedToggle');
    const chevron = el('scanAdvancedChevron');
    if (!options || !toggle) return;
    const open = options.classList.contains('d-none');
    options.classList.toggle('d-none', !open);
    toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
    if (chevron) {
      chevron.className = 'bi float-end ' + (open ? 'bi-chevron-down' : 'bi-chevron-right');
    }
  }

  let sheet = null;

  /**
   * Fill the album-only "skip if unchanged" line.
   *
   * Compares the last database update with the newest file mtime so the user
   * can see, BEFORE forcing, whether a remote scan has anything new to read.
   * Never throws: a failed comparison just leaves the line blank and the
   * checkbox usable.
   */
  async function loadFreshness(artist, album) {
    const line = el('scanFreshnessLine');
    if (!line) return;
    line.textContent = 'Checking the last database update and file timestamps…';
    const fmt = (value) => {
      if (!value) return 'unknown';
      const parsed = new Date(value);
      return isNaN(parsed.getTime()) ? value : parsed.toLocaleString();
    };
    try {
      const url = '/api/album/' + encodeURIComponent(artist) + '/'
        + encodeURIComponent(album) + '/freshness';
      const data = await global.api.getJson(url);
      if (!data || data.success === false) {
        line.textContent = 'Could not compare the database and file timestamps.';
        return;
      }
      const verdict = data.files_changed
        ? 'Files changed since the last database update.'
        : 'Files unchanged since the last database update.';
      line.textContent =
        `DB last updated: ${fmt(data.db_last_updated)} · ` +
        `Newest file: ${fmt(data.newest_file_mtime)}. ${verdict}`;
    } catch (_error) {
      line.textContent = 'Could not compare the database and file timestamps.';
    }
  }

  function open(opts) {
    const config = opts || {};
    _scope = config.scope || 'library';
    _context = { artist: config.artist || '', album: config.album || '' };

    const node = el(SHEET_ID);
    if (!node) return;
    node.dataset.scanScope = _scope;

    renderTypes();
    if (el('scanSheetStatus')) {
      el('scanSheetStatus').innerHTML = '';
      el('scanSheetStatus').setAttribute('aria-busy', 'false');
    }

    // ── `preselect` / `force`: opening the sheet ON a specific job ──
    //
    // The hero's "Force Metadata Refresh" opens the sheet already set to
    // Metadata with Force ticked, because that is a metadata-only action and
    // making the user re-choose it is the sort of double-entry the sheet exists
    // to remove.
    //
    // ⚠️ ORDER IS LOAD-BEARING: after `renderTypes()` (which writes the checked
    // attribute) and before `syncOptionState()` (which CLEARS any option the
    // selected type ignores). Setting these earlier would be overwritten by the
    // render; setting them last would leave a disabled control ticked, which is
    // the "implies an option took effect when it did not" failure this sheet
    // guards against.
    if (config.preselect && el('scanType-' + config.preselect)) {
      el('scanType-' + config.preselect).checked = true;
    }

    // Options start clear unless asked for: a Force ticked on a previous open
    // would silently re-scan the world.
    if (el('scanForceOption')) el('scanForceOption').checked = !!config.force;
    if (el('scanRestartOption')) el('scanRestartOption').checked = false;
    if (el('scanMissingLbOnly')) el('scanMissingLbOnly').checked = false;
    // A previous open's unticked stage must not silently skip work now.
    STAGE_OPTIONS.forEach((stage) => {
      const box = el(stage.id);
      if (box) box.checked = true;
    });
    syncOptionState();

    // Album-only freshness comparison. The checkbox is opt-in and starts clear,
    // matching Force — the user must choose to skip.
    const freshnessWrap = el('scanSkipIfUnchangedWrap');
    if (freshnessWrap) {
      freshnessWrap.classList.toggle('d-none', _scope !== 'album');
    }
    if (el('scanSkipIfUnchanged')) el('scanSkipIfUnchanged').checked = false;
    if (_scope === 'album' && _context.artist && _context.album) {
      loadFreshness(_context.artist, _context.album);
    } else if (el('scanFreshnessLine')) {
      el('scanFreshnessLine').textContent = '';
    }

    if (!sheet && global.bootstrap && global.bootstrap.Offcanvas) {
      sheet = global.bootstrap.Offcanvas.getOrCreateInstance(node);
    }
    if (sheet) sheet.show();
  }

  function close() {
    if (sheet) sheet.hide();
  }

  function init() {
    const node = el(SHEET_ID);
    if (!node) return;
    if (el('scanAdvancedToggle')) {
      el('scanAdvancedToggle').addEventListener('click', toggleAdvanced);
    }
    if (el('scanSheetRunBtn')) {
      el('scanSheetRunBtn').addEventListener('click', run);
    }
    if (el('scanNavidromeRescanBtn')) {
      el('scanNavidromeRescanBtn').addEventListener('click', () => triggerNavidromeRescan(false));
    }
    if (el('scanNavidromeFullRescanBtn')) {
      el('scanNavidromeFullRescanBtn').addEventListener('click', () => triggerNavidromeRescan(true));
    }
    // The sheet's scope comes from the template, so a page that includes it
    // with a different `scan_scope_kind` is correct before any JS runs.
    _scope = node.dataset.scanScope || 'library';
    renderTypes();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }

  global.ScanModal = { open, close, init, TYPES, SCOPES, selectedType, triggerNavidromeRescan };
})(window);

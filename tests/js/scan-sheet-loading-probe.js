/**
 * Behaviour probe for the scan sheet's immediate loading banner.
 *
 * Extracts the real scan-modal.js and drives run() against a stub DOM. The
 * banner must appear before preflight resolves, clear on cancel, and remain
 * with a spinner + busy button while a targeted form submit navigates.
 */
'use strict';

const fs = require('fs');
const path = require('path');

const SRC = path.join(__dirname, '..', '..', 'test_site', 'static', 'js', 'ui', 'scan-modal.js');
const src = fs.readFileSync(SRC, 'utf8');

let failures = 0;
function ok(label, cond, detail) {
  if (!cond) failures += 1;
  console.log(`  ${cond ? 'PASS' : 'FAIL'}  ${label}`);
  if (!cond && detail !== undefined) console.log(`         ${detail}`);
}

function loadModule(preflight) {
  const forms = [];
  const elements = {};

  function makeEl(tag) {
    const node = {
      tagName: String(tag || 'div').toUpperCase(),
      children: [],
      style: {},
      dataset: {},
      className: '',
      innerHTML: '',
      textContent: '',
      disabled: false,
      checked: false,
      value: '',
      type: '',
      name: '',
      attrs: {},
      classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
      setAttribute(name, value) { node.attrs[name] = String(value); },
      getAttribute(name) { return Object.prototype.hasOwnProperty.call(node.attrs, name) ? node.attrs[name] : null; },
      removeAttribute(name) { delete node.attrs[name]; },
      addEventListener() {},
      querySelector() { return null; },
      querySelectorAll() { return []; },
      closest() { return null; },
      appendChild(child) { node.children.push(child); return child; },
      submit() { forms.push(node); },
    };
    return node;
  }

  const status = makeEl('div');
  const button = makeEl('button');
  button.innerHTML = '<i class="bi bi-lightning-charge-fill"></i> Run Scan';
  const scanTypeList = makeEl('div');
  scanTypeList.querySelector = (selector) => {
    if (selector.indexOf(':checked') !== -1) return { value: 'metadata' };
    return null;
  };
  const force = makeEl('input');
  const restart = makeEl('input');
  Object.assign(elements, {
    scanSheetStatus: status,
    scanSheetRunBtn: button,
    scanTypeList,
    scanForceOption: force,
    scanRestartOption: restart,
  });

  const windowStub = {
    document: {
      readyState: 'loading',
      getElementById: (id) => elements[id] || null,
      createElement: makeEl,
      addEventListener() {},
      body: makeEl('body'),
    },
    api: { postJson: () => Promise.reject(new Error('unexpected library endpoint')) },
    toast: { success() {}, error() {} },
    ScanPreflight: preflight || null,
    buttonState: null,
    escapeHtml: (v) => String(v == null ? '' : v),
    addEventListener() {},
  };

  const closing = '})(window);';
  const at = src.lastIndexOf(closing);
  if (at === -1) throw new Error('could not find the IIFE closing marker');
  const spliced =
    src.slice(0, at) +
    `
  global.__probe = {
    open(scope, ctx) { _scope = scope; _context = ctx || {}; },
    run() { return run(); },
  };
  ` +
    src.slice(at) + '\n';
  const factory = new Function(
    'window', 'document', 'globalThis', spliced + '\nreturn window.__probe;'
  );
  const probe = factory(windowStub, windowStub.document, windowStub);
  probe.__forms = forms;
  probe.__button = button;
  probe.__status = status;
  return probe;
}

(async () => {
  console.log('loading banner');
  {
    let resolvePreflight;
    const probe = loadModule({
      confirmIfRunning: () => new Promise((resolve) => { resolvePreflight = resolve; }),
    });
    probe.open('album', { artist: 'A', album: 'B' });
    const pending = probe.run();

    // run() is async but executes synchronously through the first await, so the
    // banner must already be rendered while preflight waits.
    ok('banner appears before preflight resolves',
       probe.__status.innerHTML.includes('scan-run-banner'));
    ok('banner contains a spinner',
       probe.__status.innerHTML.includes('spinner-border'));
    ok('status region is aria-busy while waiting',
       probe.__status.getAttribute('aria-busy') === 'true');
    ok('Run button is disabled while waiting', probe.__button.disabled === true);
    ok('Run button shows starting text',
       probe.__button.innerHTML.includes('Starting'));

    resolvePreflight(false);
    await pending;
    ok('cancel clears the banner', probe.__status.innerHTML === '');
    ok('cancel restores the button', probe.__button.disabled === false);
    ok('cancel does not submit a form', probe.__forms.length === 0);
  }

  console.log('\nstarting after preflight');
  {
    const probe = loadModule({
      confirmIfRunning: () => Promise.resolve(true),
    });
    probe.open('album', { artist: 'A', album: 'B' });
    await probe.run();
    ok('targeted form was submitted', probe.__forms.length === 1);
    ok('banner stays visible while navigating',
       probe.__status.innerHTML.includes('scan-run-banner'));
    ok('banner says starting, not checking',
       probe.__status.innerHTML.includes('scan-run-banner-starting'));
    ok('button remains busy until navigation',
       probe.__button.disabled === true);
    ok('form route is album-custom',
       probe.__forms[0] && probe.__forms[0].action === '/scan/album-custom');
  }

  console.log(`\n${failures === 0 ? 'ALL PASS' : failures + ' FAILURE(S)'}`);
  process.exit(failures === 0 ? 0 : 1);
})();

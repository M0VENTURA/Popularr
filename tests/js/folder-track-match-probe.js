/**
 * Behavioural probe: the "N/M in this folder" checklist must not report a
 * track as MISSING when its file is sitting in the folder under a different
 * filename shape.
 *
 * Usage:  node tests/js/folder-track-match-probe.js <path-to-monitor.js>
 * Output: a single JSON line on stdout.
 *
 * WHY THIS LIVES IN A FILE
 * ------------------------
 * It drives the SHIPPED `_normaliseTrackKey` / `matchedTrackKeys` /
 * `countMatched` / `trackListHtml`. A structural assertion ("the source calls
 * toLowerCase") cannot prove that "Don’t Stop Me Now" matches
 * "Don't Stop Me Now.flac"; brace-matching the functions and executing them
 * can.
 */
'use strict';

const fs = require('fs');
const { extractFn } = require('./_extract');

const SRC_PATH = process.argv[2];
if (!SRC_PATH) {
  console.error('usage: node folder-track-match-probe.js <path-to-monitor.js>');
  process.exit(2);
}

const SRC = fs.readFileSync(SRC_PATH, 'utf8');

const needed = [
  '_normaliseTrackKey',
  '_trackKeyVariants',
  'matchedTrackKeys',
  'countMatched',
  'trackListHtml',
];
const missing = needed.filter((name) => !extractFn(SRC, name));
if (missing.length) {
  console.log(JSON.stringify({ error: 'missing functions: ' + missing.join(', ') }));
  process.exit(0);
}

const harness = [
  'function esc(value) {',
  '  return String(value == null ? "" : value)',
  '    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")',
  '    .replace(/"/g, "&quot;").replace(/\'/g, "&#39;");',
  '}',
  ...needed.map((name) => extractFn(SRC, name)),
  'return { _normaliseTrackKey, _trackKeyVariants, matchedTrackKeys, countMatched, trackListHtml };',
].join('\n');

let api;
try {
  api = new Function(harness)();
} catch (err) {
  console.log(JSON.stringify({ error: 'harness build failed: ' + err.message }));
  process.exit(0);
}

const { _normaliseTrackKey, _trackKeyVariants, matchedTrackKeys, countMatched, trackListHtml } = api;

const checks = [];
function check(name, cond, detail) {
  checks.push({ name, pass: !!cond, detail: detail === undefined ? null : detail });
}

function has(keys, title) {
  return !!keys[_normaliseTrackKey(title)];
}

// 1. Typographic apostrophe: file uses a straight quote, release a curly one.
check(
  'curly vs straight apostrophe',
  _normaliseTrackKey("Don’t Stop Me Now") === _normaliseTrackKey("Don't Stop Me Now.flac"),
  [_normaliseTrackKey('Don’t Stop Me Now'), _normaliseTrackKey("Don't Stop Me Now.flac")],
);

// 2. Diacritics are folded on both sides.
check(
  'diacritics folded',
  _normaliseTrackKey('Sich Öffnen') === _normaliseTrackKey('Sich Offnen.flac'),
  [_normaliseTrackKey('Sich Öffnen'), _normaliseTrackKey('Sich Offnen.flac')],
);

// 3. The prefix shapes that were missed.
const cases = [
  ['Artist - Album - 03 - Song.flac', 'Song'],
  ['03. Song.flac', 'Song'],
  ['1-03 Song.flac', 'Song'],
  ['03 Song.flac', 'Song'],
  ['01 - Song.flac', 'Song'],
];
for (const [fileName, title] of cases) {
  const keys = matchedTrackKeys({ files: [{ name: fileName, is_audio: true }] });
  check('filename shape matches: ' + fileName, has(keys, title), Object.keys(keys));
}

// 4. A file whose NAME is not the title still matches through its tag.
const tagKeys = matchedTrackKeys({
  files: [{ name: '01.flac', title: 'Song', is_audio: true }],
});
check('tag-only filename matches by title', has(tagKeys, 'Song'), Object.keys(tagKeys));

// 5. COVER ART must not create track keys.
const artKeys = matchedTrackKeys({
  files: [{ name: 'cover.jpg', title: 'Song', is_audio: false }],
});
check('non-audio files are ignored', Object.keys(artKeys).length === 0, Object.keys(artKeys));

// 6. CONTROLS: an edition marker must NOT collapse onto the plain title.
const liveKeys = matchedTrackKeys({
  files: [{ name: '03 - Song (Live).flac', is_audio: true }],
});
check('(Live) is not collapsed', !has(liveKeys, 'Song'), Object.keys(liveKeys));

// 7. CONTROLS: exact membership, never substring.
const dieKeys = matchedTrackKeys({ files: [{ name: 'Dieter.flac', is_audio: true }] });
check('Die does not match Dieter', !has(dieKeys, 'Die'), Object.keys(dieKeys));

// 8. The checklist count uses the same keys.
const countKeys = matchedTrackKeys({
  files: [
    { name: '01 - One.flac', is_audio: true },
    { name: '02 - Two.flac', is_audio: true },
  ],
});
check(
  'countMatched counts present titles',
  countMatched(['One', 'Three'], countKeys) === 1,
  countMatched(['One', 'Three'], countKeys),
);
const rendered = trackListHtml(['One', 'Three'], countKeys);
check('trackListHtml reports matched/total', rendered.matched === 1 && rendered.total === 2,
  { matched: rendered.matched, total: rendered.total });

// 9. Variants exist for the manual case (sanity on _trackKeyVariants).
const variantKeys = _trackKeyVariants('Artist - Album - 03 - Song.flac');
check('variants include the folded title', variantKeys.indexOf('song') >= 0, variantKeys);

const failed = checks.filter((c) => !c.pass);
console.log(JSON.stringify({ total: checks.length, failed: failed.length, checks }));

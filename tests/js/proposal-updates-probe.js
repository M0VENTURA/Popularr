/**
 * Behavioural probe: a MusicBrainz proposal with zero writable changes must
 * report "nothing to apply".
 *
 * Usage:  node tests/js/proposal-updates-probe.js <path-to-metadata-review.js>
 * Output: a single JSON line on stdout.
 *
 * WHY THIS LIVES IN A FILE
 * ------------------------
 * It drives the SHIPPED `proposalHasUpdates` rather than a reimplementation,
 * so the decision the review banner and the toasts key off cannot drift from
 * the code that renders them.
 */
'use strict';

const fs = require('fs');
const { extractFn } = require('./_extract');

const SRC_PATH = process.argv[2];
if (!SRC_PATH) {
  console.error('usage: node proposal-updates-probe.js <path-to-metadata-review.js>');
  process.exit(2);
}

const SRC = fs.readFileSync(SRC_PATH, 'utf8');
const fn = extractFn(SRC, 'proposalHasUpdates');
if (!fn) {
  console.log(JSON.stringify({ error: 'missing function: proposalHasUpdates' }));
  process.exit(0);
}

let proposalHasUpdates;
try {
  proposalHasUpdates = new Function(fn + '\nreturn proposalHasUpdates;')();
} catch (err) {
  console.log(JSON.stringify({ error: 'harness build failed: ' + err.message }));
  process.exit(0);
}

const checks = [];
function check(name, cond, detail) {
  checks.push({ name, pass: !!cond, detail: detail === undefined ? null : detail });
}

check(
  'empty proposal has no updates',
  proposalHasUpdates({
    success: true,
    album_changes: [],
    track_changes: [],
    counts: { album_changes: 0, tracks_changed: 0 },
  }) === false,
);

check(
  'duration-only proposal has no updates',
  proposalHasUpdates({
    success: true,
    album_changes: [],
    track_changes: [],
    duration_checks: [{ track_id: 1 }],
    counts: { album_changes: 0, tracks_changed: 0, duration_mismatches: 1 },
  }) === false,
);

check(
  'an album field counts',
  proposalHasUpdates({
    success: true,
    album_changes: [{ field: 'album_title', proposed: 'X' }],
    track_changes: [],
    counts: { album_changes: 1, tracks_changed: 0 },
  }) === true,
);

check(
  'a track row with no changes does not count',
  proposalHasUpdates({
    success: true,
    album_changes: [],
    track_changes: [{ track_id: 1, changes: [] }],
    counts: { album_changes: 0, tracks_changed: 0 },
  }) === false,
);

check(
  'a track row with changes counts',
  proposalHasUpdates({
    success: true,
    album_changes: [],
    track_changes: [{ track_id: 1, changes: [{ field: 'title' }] }],
    counts: { album_changes: 0, tracks_changed: 1 },
  }) === true,
);

check(
  'counts are authoritative when arrays are missing',
  proposalHasUpdates({
    success: true,
    counts: { album_changes: 0, tracks_changed: 2 },
  }) === true,
);

check(
  'a failed proposal has no updates',
  proposalHasUpdates({ success: false, album_changes: [], track_changes: [] }) === false,
);

const failed = checks.filter((c) => !c.pass);
console.log(JSON.stringify({ total: checks.length, failed: failed.length, checks }));

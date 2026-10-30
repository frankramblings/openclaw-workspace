import { test } from 'node:test';
import assert from 'node:assert';
import { overlayJobs, jobHtml, detachedJob, LONG_LIVED_MS } from '../redesign/live/jobs.js';

const rec = (over = {}) => ({
  id: 'job:r566', kind: 'job', source: 'job', label: 'render 566',
  session_key: null, turn_id: null, state: 'running', pct: 55, eta: 60,
  detail: 'frame 300/540', error: '', created: 1, updated: 2,
  extra: { native: { id: 'r566', label: 'render 566', status: 'running', pct: 55, bytesDone: 10, thread: 'abc' } },
  ...over,
});

test('job records map to native overlay shape', () => {
  const [j] = overlayJobs([rec()]);
  assert.equal(j.id, 'r566');
  assert.equal(j.bytesDone, 10);          // arbitrary native fields survive
  assert.equal(j.thread, 'abc');          // "mine" highlighting still works
});

test('stalled keeps running status and injects stalled', () => {
  const [j] = overlayJobs([rec({ state: 'stalled' })]);
  assert.equal(j.status, 'running');
  assert.ok(j.stalled);
});

test('stalled duration derives from updated_epoch', () => {
  const nowS = Date.now() / 1000;
  const [j] = overlayJobs([rec({
    state: 'stalled',
    extra: { native: { id: 'r566', label: 'render 566', status: 'running' }, updated_epoch: nowS - 120 },
  })]);
  assert.equal(j.status, 'running');
  assert.ok(j.stalled >= 119 && j.stalled <= 122);
});

// FINAL review, critical 1 (overlay half). `interrupted` is not a failure —
// no exit status was ever observed. Same rule as the in-chat rows.
test('interrupted is its own status, not failed', () => {
  const [j] = overlayJobs([rec({ state: 'interrupted' })]);
  assert.equal(j.status, 'interrupted');
});

test('interrupted never invents an error the registry did not report', () => {
  const [j] = overlayJobs([rec({ state: 'interrupted', error: '' })]);
  assert.ok(!j.error, 'no fabricated error text');
  assert.doesNotMatch(JSON.stringify(j), /backend restart/i);
  const [k] = overlayJobs([rec({
    state: 'interrupted',
    extra: { native: { id: 'r566', label: 'render 566', status: 'running', error: 'ffmpeg 137' } },
  })]);
  assert.equal(k.error, 'ffmpeg 137');
});

test('the interrupted overlay row renders neutral, honest copy', () => {
  const html = jobHtml({ id: 'r566', label: 'render 566', kind: 'render', status: 'interrupted' }, false);
  assert.match(html, /stopped · outcome unknown/);
  assert.match(html, /lj-job[^"]*\binterrupted\b/);
  assert.doesNotMatch(html, /\bfailed\b/);
});

test('non-job sources are excluded', () => {
  assert.deepEqual(overlayJobs([rec({ source: 'taskfile' })]), []);
});


// Detached rows (observed processes, systemd units, bin/task files) used to be
// dropped by the overlay (source !== 'job') and, having no session, by the
// in-chat dock as well, so they were shown nowhere.
const NOW = 1_800_000_000_000;
const obs = (over = {}) => ({
  id: 'observed:unit:abc', kind: 'observed', source: 'observed',
  label: '/usr/bin/bash -lc "cat a b | claude -p"', session_key: null,
  state: 'running', pct: null, eta: null, detail: '', error: '',
  created: NOW - 5 * 60_000, updated: NOW,
  extra: { unit: 'ew-macbar.service', subtree: [1] }, ...over,
});

test('an observed unit row is listed, labelled by its unit name', () => {
  const [j] = overlayJobs([obs()]);
  assert.equal(j.label, 'ew-macbar');
  assert.equal(j.status, 'running');
  assert.equal(j.id, 'observed:unit:abc');
});

test('an observed non-unit row falls back to a trimmed command', () => {
  const j = detachedJob(obs({ extra: {} }), NOW);
  assert.match(j.label, /^cat a b/);
});

test('a bin/task file row keeps its label and kind', () => {
  const j = detachedJob({
    id: 'taskfile:bwg-1', source: 'taskfile', label: 'BwG render 571',
    state: 'running', pct: 40, detail: 'encode', error: '', created: NOW - 1000,
    updated: NOW, extra: { native: { kind: 'render' } },
  }, NOW);
  assert.equal(j.label, 'BwG render 571');
  assert.equal(j.kind, 'render');
  assert.equal(j.pct, 40);
});

test('a long-lived running row (VM, daemon) is hidden, a terminal one is not', () => {
  const old = NOW - LONG_LIVED_MS - 1;
  assert.equal(detachedJob(obs({ created: old }), NOW), null);
  assert.equal(detachedJob(obs({ created: old, state: 'stalled' }), NOW), null);
  assert.ok(detachedJob(obs({ created: old, state: 'done' }), NOW));
});

test('detached done/failed/interrupted map to their own statuses', () => {
  assert.equal(detachedJob(obs({ state: 'done' }), NOW).status, 'done');
  const f = detachedJob(obs({ state: 'failed', error: 'exited 3' }), NOW);
  assert.equal(f.status, 'failed');
  assert.equal(f.error, 'exited 3');
  assert.equal(detachedJob(obs({ state: 'interrupted' }), NOW).status, 'interrupted');
});

test('a stalled detached row reports how long it has been quiet', () => {
  const j = detachedJob(obs({ state: 'stalled', updated: NOW - 90_000 }), NOW);
  assert.equal(j.status, 'running');
  assert.ok(j.stalled >= 89 && j.stalled <= 91);
});

test('detached rows render through jobHtml without throwing', () => {
  const html = jobHtml(detachedJob(obs(), NOW), false);
  assert.match(html, /ew-macbar/);
});

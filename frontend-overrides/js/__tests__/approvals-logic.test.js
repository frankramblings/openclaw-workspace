import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  toCard, visibleSlice, approveBody, approvalCardHtml, historyRowHtml,
  ageLabel, expiryLabel, outcomeLabel, firstLine, VISIBLE_CAP,
} from '../redesign/live/approvals-logic.js';

const esc = (s) => String(s == null ? '' : s)
  .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');

const NOW = 1_700_000_000_000;
const rec = (over = {}) => ({
  id: 'abc123', title: 'Text Marissa', summary: 'Send the dinner text.\nSecond line.',
  source: 'nudge-engine', kind: 'message_send', risk: 'medium', status: 'pending',
  created_ms: NOW - 5 * 60000, updated_ms: NOW, expires_ms: NOW + 3 * 3600 * 1000,
  draft: { text: 'Running late', to: '+16175550100' }, edited_draft: null, decision: null,
  handler: 'signal_send', result: '', ...over,
});

test('labels: age, expiry, first line, outcome', () => {
  assert.equal(ageLabel(NOW - 30000, NOW), 'now');
  assert.equal(ageLabel(NOW - 5 * 60000, NOW), '5m');
  assert.equal(ageLabel(NOW - 3 * 3600000, NOW), '3h');
  assert.equal(ageLabel(NOW - 2 * 86400000, NOW), '2d');
  assert.equal(expiryLabel(NOW + 3 * 3600000, NOW), 'expires in 3h');
  assert.equal(expiryLabel(NOW + 30000, NOW), 'expiring');
  assert.equal(firstLine('\n  hello\nworld'), 'hello');
  assert.equal(outcomeLabel('executed'), 'Approved, sent');
  assert.equal(outcomeLabel('failed'), 'Approved, send failed');
});

test('toCard maps the backend record to the render model', () => {
  const c = toCard(rec(), NOW);
  assert.equal(c.id, 'abc123');
  assert.equal(c.kind, 'Message');
  assert.equal(c.risk, 'medium');
  assert.equal(c.age, '5m');
  assert.equal(c.expiry, 'expires in 3h');
  assert.equal(c.draftText, 'Running late');
  assert.equal(c.to, '+16175550100');
  assert.equal(c.handler, 'signal_send');
  assert.equal(c.hasDraft, true);
  const edited = toCard(rec({ edited_draft: { text: 'Running 30 late' } }), NOW);
  assert.equal(edited.draftText, 'Running 30 late');
  assert.equal(edited.edited, true);
  assert.equal(toCard(rec({ handler: 'none' }), NOW).handler, '');
});

test('visibleSlice caps at 5 and reports the fold', () => {
  const items = Array.from({ length: 8 }, (_, i) => ({ id: String(i) }));
  const v = visibleSlice(items, false);
  assert.equal(v.shown.length, VISIBLE_CAP);
  assert.equal(v.hidden, 3);
  assert.equal(visibleSlice(items, true).hidden, 0);
  assert.equal(visibleSlice(items.slice(0, 5), false).hidden, 0);
});

test('approveBody sends edited_draft only when the text changed', () => {
  const p = rec();
  assert.deepEqual(approveBody(p, null, ''), {});
  assert.deepEqual(approveBody(p, 'Running late', '  '), {});
  assert.deepEqual(approveBody(p, 'Running 30 late', 'go'),
    { note: 'go', edited_draft: { text: 'Running 30 late', to: '+16175550100' } });
});

test('card html escapes agent text and renders the three actions', () => {
  const c = toCard(rec({ title: '<b>x</b>', summary: 'a & b', draft: { text: '<script>' } }), NOW);
  const html = approvalCardHtml(c, esc);
  assert.doesNotMatch(html, /<b>x<\/b>/);
  assert.match(html, /&lt;b&gt;x&lt;\/b&gt;/);
  assert.match(html, /a &amp; b/);
  assert.match(html, /&lt;script&gt;/);
  assert.match(html, /data-act="apprApprove"/);
  assert.match(html, /data-act="apprEdit"/);
  assert.match(html, /data-act="apprReject"/);
  assert.match(html, /appr-risk medium/);
  assert.match(html, /from nudge-engine · 5m · expires in 3h/);
});

test('card html editing state shows a textarea and Approve edited; no Edit without a draft', () => {
  const c = toCard(rec(), NOW);
  const editing = approvalCardHtml(c, esc, { editing: true, draft: 'new "text"' });
  assert.match(editing, /data-model="apprDraft"/);
  assert.match(editing, /new &quot;text&quot;/);
  assert.match(editing, /apprApproveEdited/);
  assert.doesNotMatch(editing, /data-act="apprApprove"/);
  const rejecting = approvalCardHtml(c, esc, { rejecting: true });
  assert.match(rejecting, /data-model="apprNote"/);
  assert.match(rejecting, /apprRejectConfirm/);
  const noDraft = approvalCardHtml(toCard(rec({ draft: null }), NOW), esc);
  assert.doesNotMatch(noDraft, /apprEdit/);
  assert.match(approvalCardHtml(c, esc, { busy: true }), /Working/);
});

test('history row carries the outcome, note and result', () => {
  const c = toCard(rec({ status: 'failed', result: 'signal_send: boom',
    decision: { by: 'frank', at_ms: NOW - 60000, note: 'ok' } }), NOW);
  const html = historyRowHtml(c, esc, NOW);
  assert.match(html, /Approved, send failed/);
  assert.match(html, /note: ok/);
  assert.match(html, /signal_send: boom/);
  assert.match(html, /1m ago/);
});

test('history row says "just now" for a fresh decision, never "now ago"', () => {
  const c = toCard(rec({ status: 'rejected', decision: { by: 'frank', at_ms: NOW - 5000, note: '' } }), NOW);
  const html = historyRowHtml(c, esc, NOW);
  assert.match(html, /just now/);
  assert.doesNotMatch(html, /now ago/);
});

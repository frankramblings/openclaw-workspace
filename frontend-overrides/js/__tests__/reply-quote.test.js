import { test } from 'node:test';
import assert from 'node:assert';
import {
  makeReplyTarget, buildReplyText, parseReplyText, replyBody, targetFromText,
  activeReply, replyChipHtml, replyBarHtml, replyPreview, WHOLE_MAX,
} from '../redesign/live/reply-quote.js';
import { selectionTarget, pillPosition } from '../redesign/live/reply-select.js';
import { assistantToolbar, userSheet } from '../redesign/mobile/mobile-msg-tools.js';

const esc = (s) => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/"/g, '&quot;');
const asst = { id: 'a1', role: 'assistant', text: 'Spotify claim: reply soon.\nDover dates next.' };

test('whole-message reply round-trips through build/parse', () => {
  const t = makeReplyTarget(asst, '', 'Gary');
  assert.strictEqual(t.kind, 'whole');
  const out = buildReplyText(t, 'do the Spotify one first');
  assert.ok(out.startsWith('> ↪ Replying to Gary:\n> Spotify claim: reply soon.\n> Dover dates next.\n\n'));
  const p = parseReplyText(out);
  assert.deepStrictEqual(p, { who: 'Gary', kind: 'whole', quote: asst.text, body: 'do the Spotify one first' });
  assert.strictEqual(replyBody(out), 'do the Spotify one first');
});

test('selection reply quotes only the selected passage', () => {
  const t = makeReplyTarget(asst, '  Dover dates next.  ', 'Gary');
  assert.strictEqual(t.kind, 'selection');
  assert.strictEqual(t.quote, 'Dover dates next.');
  const p = parseReplyText(buildReplyText(t, 'which dates?'));
  assert.strictEqual(p.kind, 'selection');
  assert.strictEqual(p.quote, 'Dover dates next.');
  assert.strictEqual(p.body, 'which dates?');
});

test('long whole-message reply is excerpted and labelled', () => {
  const t = makeReplyTarget({ id: 'a2', role: 'assistant', text: 'x'.repeat(WHOLE_MAX + 50) }, '', 'Gary');
  assert.strictEqual(t.kind, 'excerpt');
  assert.ok(t.quote.endsWith('…'));
  assert.match(buildReplyText(t, 'hi'), /^> ↪ Replying to Gary \(excerpt\):\n/);
});

test('multi-paragraph quotes and bodies survive; blank quote lines stay quoted', () => {
  const t = makeReplyTarget({ id: 'a3', role: 'assistant', text: 'one\n\ntwo' }, '', 'Gary');
  const out = buildReplyText(t, 'line a\n\n> my own quote\nline b');
  const p = parseReplyText(out);
  assert.strictEqual(p.quote, 'one\n\ntwo');
  assert.strictEqual(p.body, 'line a\n\n> my own quote\nline b');
});

test('replying to your own message names it', () => {
  const t = makeReplyTarget({ id: 'u1', role: 'user', text: 'earlier ask' }, '', 'Gary');
  assert.match(buildReplyText(t, 'more'), /^> ↪ Replying to my earlier message:\n> earlier ask\n\nmore$/);
});

test('ordinary text and ordinary blockquotes are not replies', () => {
  assert.strictEqual(parseReplyText('hello'), null);
  assert.strictEqual(parseReplyText('> just a quote\n\nhello'), null);
  assert.strictEqual(replyBody('> just a quote\n\nhello'), '> just a quote\n\nhello');
  assert.strictEqual(buildReplyText(null, 'plain'), 'plain');
});

test('attachment-only reply has no trailing blank body', () => {
  const t = makeReplyTarget(asst, 'Dover', 'Gary');
  const out = buildReplyText(t, '');
  assert.ok(!out.endsWith('\n'));
  assert.strictEqual(parseReplyText(out).body, '');
});

test('targetFromText restores the composing target (queue recall)', () => {
  const t = makeReplyTarget(asst, 'Dover dates next.', 'Gary');
  const r = targetFromText(buildReplyText(t, 'typed'));
  assert.strictEqual(r.body, 'typed');
  assert.strictEqual(r.target.quote, 'Dover dates next.');
  assert.strictEqual(r.target.kind, 'selection');
  assert.deepStrictEqual(targetFromText('plain'), { target: null, body: 'plain' });
});

test('activeReply only applies to the thread it was started in', () => {
  const r = { sid: 's1', quote: 'q', who: 'Gary', kind: 'whole' };
  assert.strictEqual(activeReply({ activeId: 's1', replyTo: r }), r);
  assert.strictEqual(activeReply({ activeId: 's2', replyTo: r }), null);
  assert.strictEqual(activeReply({ activeId: 's1' }), null);
  assert.strictEqual(activeReply(null), null);
});

test('chip and bar markup escape the quote and expose cancel', () => {
  const t = makeReplyTarget({ id: 'a4', role: 'assistant', text: '<b>"hi"</b>' }, '', 'Gary');
  const bar = replyBarHtml(t, esc);
  assert.match(bar, /data-act="cancelReply"/);
  assert.ok(!bar.includes('<b>'));
  const chip = replyChipHtml(parseReplyText(buildReplyText(t, 'x')), esc);
  assert.ok(chip.includes('&lt;b') && !chip.includes('<b>'));
  assert.strictEqual(replyBarHtml(null, esc), '');
  assert.strictEqual(replyChipHtml(null, esc), '');
  assert.ok(replyPreview('a'.repeat(500)).length <= 140);
});

test('mobile toolbar and sheet offer Reply', () => {
  const st = { live: { chat: { mobileSheetMsgId: 'u1', msgMenuOpen: null } } };
  assert.match(assistantToolbar({ id: 'a1', role: 'assistant', text: 'hello' }, st), /data-act="replyToMessage"[^>]*data-arg="a1"/);
  assert.match(userSheet({ id: 'u1', role: 'user', text: 'hi' }, st), /data-act="replyToMessage"[^>]*data-arg="u1"/);
});

// --- selectionTarget with minimal fake DOM nodes
function el(attrs = {}, parent = null, matches = []) {
  return {
    nodeType: 1, parentElement: parent, _attrs: attrs, _matches: matches,
    getAttribute(k) { return this._attrs[k] ?? null; },
    closest(selList) {
      for (let n = this; n; n = n.parentElement) {
        for (const sel of selList.split(',')) {
          if (sel === '[data-msg-id]' ? n._attrs['data-msg-id'] != null : n._matches.includes(sel)) return n;
        }
      }
      return null;
    },
  };
}
const textIn = (parent) => ({ nodeType: 3, parentElement: parent });
const selOf = (a, f, text) => ({ isCollapsed: false, rangeCount: 1, anchorNode: a, focusNode: f, toString: () => text });

test('selectionTarget accepts a selection inside one message', () => {
  const msg = el({ 'data-msg-id': 'a1' });
  const p = el({}, msg);
  assert.deepStrictEqual(selectionTarget(selOf(textIn(p), textIn(p), ' Dover dates ')), { msgId: 'a1', text: 'Dover dates' });
});

test('selectionTarget rejects cross-message, streaming, toolbar and empty selections', () => {
  const m1 = el({ 'data-msg-id': 'a1' });
  const m2 = el({ 'data-msg-id': 'a2' });
  assert.strictEqual(selectionTarget(selOf(textIn(m1), textIn(m2), 'spans two')), null);
  const live = el({ 'data-msg-id': 'a3', 'data-streaming': '1' });
  assert.strictEqual(selectionTarget(selOf(textIn(live), textIn(live), 'streaming')), null);
  const tools = el({}, m1, ['.msg-tools']);
  assert.strictEqual(selectionTarget(selOf(textIn(tools), textIn(tools), 'Copy')), null);
  assert.strictEqual(selectionTarget(selOf(textIn(m1), textIn(m1), ' ')), null);
  assert.strictEqual(selectionTarget({ isCollapsed: true, rangeCount: 1 }), null);
  const outside = el({});
  assert.strictEqual(selectionTarget(selOf(textIn(outside), textIn(outside), 'not a message')), null);
});

test('pillPosition stays on screen and flips above near the bottom edge', () => {
  const p1 = pillPosition({ right: 400, bottom: 300, top: 280 }, 1000, 800);
  assert.deepStrictEqual(p1, { left: 358, top: 308 });
  const p2 = pillPosition({ right: 995, bottom: 790, top: 770 }, 1000, 800);
  assert.ok(p2.top < 770 && p2.left <= 1000 - 84 - 8);
  assert.ok(pillPosition({ right: 5, bottom: 100, top: 80 }, 400, 800).left >= 8);
});

test('previews are plain text; the quote itself keeps its markdown', () => {
  const t = makeReplyTarget({ id: 'a5', role: 'assistant', text: '## Status\n- **Room is up**: see [the page](http://x.test/a) and `run`' }, '', 'Gary');
  assert.strictEqual(replyPreview(t.quote), 'Status Room is up: see the page and run');
  assert.ok(buildReplyText(t, 'ok').includes('> - **Room is up**: see [the page](http://x.test/a) and `run`'));
});

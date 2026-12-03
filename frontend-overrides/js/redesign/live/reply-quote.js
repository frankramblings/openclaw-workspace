// Reply-to-message: pure helpers. No DOM, no state.
//
// A reply travels INSIDE the message text as a leading markdown blockquote, so
// it needs no backend or gateway change, survives history reloads, and reads
// correctly to the agent (and in any other client) as a plain quote:
//
//   > ↪ Replying to Gary (selected text):
//   > the quoted lines
//
//   what the user typed
//
// buildReplyText() writes that shape; parseReplyText() reads it back so the
// user bubble can render the quote as a compact chip instead of raw markup.

const MARK = '↪ Replying to ';
export const WHOLE_MAX = 280;   // whole-message replies quote an excerpt
export const SELECT_MAX = 2000; // a selected passage is quoted (almost) in full
const KIND_LABEL = { selection: ' (selected text)', excerpt: ' (excerpt)' };

// One-line preview for the composer bar / bubble chip.
export function replyPreview(quote, max = 140) {
  // Previews are plain text: drop the markdown markup a whole-message quote
  // carries (the full quote sent to the agent keeps it).
  const flat = String(quote || '')
    .replace(/!?\[([^\]]*)\]\([^)]*\)/g, '$1')
    .replace(/(\*\*|__|~~|`)/g, '')
    .replace(/^\s{0,3}(#{1,6}|[-*+]|>)\s+/gm, '')
    .replace(/\s+/g, ' ').trim();
  return flat.length > max ? flat.slice(0, max - 1).trimEnd() + '…' : flat;
}

function clip(text, max) {
  const t = String(text || '').replace(/\r\n?/g, '\n').trim();
  if (t.length <= max) return { text: t, clipped: false };
  return { text: t.slice(0, max).trimEnd() + '…', clipped: true };
}

// Build the reply target held in chat state while composing.
//   msg       — the thread message being replied to ({id, role, text})
//   selection — the highlighted passage, or '' to reply to the whole message
export function makeReplyTarget(msg, selection, agentName) {
  if (!msg) return null;
  const sel = String(selection || '').trim();
  const { text, clipped } = sel ? clip(sel, SELECT_MAX) : clip(msg.text, WHOLE_MAX);
  if (!text) return null;
  return {
    msgId: msg.id,
    who: msg.role === 'user' ? 'my earlier message' : (agentName || 'the assistant'),
    kind: sel ? 'selection' : (clipped ? 'excerpt' : 'whole'),
    quote: text,
  };
}

// Compose the outgoing message text. No target → text unchanged.
export function buildReplyText(target, text) {
  const body = String(text || '');
  if (!target || !target.quote) return body;
  const head = `> ${MARK}${target.who}${KIND_LABEL[target.kind] || ''}:`;
  const quoted = target.quote.split('\n').map((l) => (l ? `> ${l}` : '>')).join('\n');
  return body ? `${head}\n${quoted}\n\n${body}` : `${head}\n${quoted}`;
}

// Inverse of buildReplyText. Returns null when `text` is not a reply.
export function parseReplyText(text) {
  const src = String(text || '');
  if (!src.startsWith(`> ${MARK}`)) return null;
  const lines = src.split('\n');
  const m = /^> ↪ Replying to (.+?)( \((selected text|excerpt)\))?:\s*$/.exec(lines[0]);
  if (!m) return null;
  let i = 1;
  const quote = [];
  while (i < lines.length && lines[i].startsWith('>')) {
    quote.push(lines[i].replace(/^> ?/, ''));
    i += 1;
  }
  if (!quote.length) return null;
  while (i < lines.length && lines[i].trim() === '') i += 1;
  return {
    who: m[1],
    kind: m[3] === 'selected text' ? 'selection' : (m[3] === 'excerpt' ? 'excerpt' : 'whole'),
    quote: quote.join('\n'),
    body: lines.slice(i).join('\n'),
  };
}

// The user's own words, without any reply quote (queue banners, previews).
export function replyBody(text) {
  const p = parseReplyText(text);
  return p ? p.body : String(text || '');
}

// Restore a composing target from already-built text (queue recall, a failed
// send putting the draft back). msgId is unknown by then; the quote is enough.
export function targetFromText(text) {
  const p = parseReplyText(text);
  return p ? { target: { msgId: null, who: p.who, kind: p.kind, quote: p.quote }, body: p.body }
           : { target: null, body: String(text || '') };
}

// The reply being composed, if it belongs to the thread on screen.
export function activeReply(chat) {
  const r = chat && chat.replyTo;
  return r && r.quote && r.sid === (chat.activeId || null) ? r : null;
}

// Shared markup: the "Replying to …" chip shown in a sent user bubble.
export function replyChipHtml(parsed, esc) {
  if (!parsed) return '';
  const label = parsed.kind === 'selection' ? `${parsed.who} · selected text` : parsed.who;
  return `<div class="reply-chip" title="${esc(parsed.quote)}">`
    + `<span class="reply-chip-who">↪ ${esc(label)}</span>`
    + `<span class="reply-chip-q">${esc(replyPreview(parsed.quote, 220))}</span>`
    + `</div>`;
}

// Shared markup: the bar above the composer while a reply is being written.
export function replyBarHtml(target, esc, cls = 'reply-bar') {
  if (!target || !target.quote) return '';
  const label = target.kind === 'selection' ? `${target.who} · selected text` : target.who;
  return `<div class="${cls}" role="status">`
    + `<span class="reply-bar-who">↪ Replying to ${esc(label)}</span>`
    + `<span class="reply-bar-q">${esc(replyPreview(target.quote))}</span>`
    + `<button class="reply-bar-x ocbtn" data-act="cancelReply" title="Cancel reply" aria-label="Cancel reply">✕</button>`
    + `</div>`;
}

// Reply-to-selection: highlight text inside a chat message and a small
// "Reply" pill appears by the selection. Clicking it quotes just that passage
// (the replyToMessage action reads the live selection itself).
//
// The pill lives on <body>, outside #oc-root, so the app's re-renders never
// tear it down mid-selection. selectionTarget() is pure for tests.

// Which message (if any) a selection belongs to. Both ends must sit inside the
// same message's text, and never in its toolbar, an editor, or a live stream.
export function selectionTarget(sel) {
  if (!sel || sel.isCollapsed || !sel.rangeCount) return null;
  const text = String(sel.toString() || '').trim();
  if (text.length < 2) return null;
  const elOf = (n) => (n && (n.nodeType === 1 ? n : n.parentElement)) || null;
  const a = elOf(sel.anchorNode);
  const f = elOf(sel.focusNode);
  if (!a || !f || !a.closest || !f.closest) return null;
  const SKIP = '.msg-tools,.m-msg-toolbar,textarea,input,.msg-edit-bar,.reply-chip';
  if (a.closest(SKIP) || f.closest(SKIP)) return null;
  const host = a.closest('[data-msg-id]');
  if (!host || host !== f.closest('[data-msg-id]')) return null;
  if (host.getAttribute('data-streaming')) return null;
  return { msgId: host.getAttribute('data-msg-id'), text };
}

// Where to put the pill: just under the end of the selection, kept on screen.
export function pillPosition(rect, vw, vh, pill = { w: 84, h: 34 }) {
  let left = rect.right - pill.w / 2;
  let top = rect.bottom + 8;
  if (top + pill.h > vh - 8) top = Math.max(8, rect.top - pill.h - 8);
  left = Math.min(Math.max(8, left), vw - pill.w - 8);
  return { left: Math.round(left), top: Math.round(top) };
}

export function wireReplySelection({ onReply }) {
  if (typeof document === 'undefined') return;
  let pill = null;
  let current = null;
  let timer = null;

  const hide = () => { current = null; if (pill) pill.style.display = 'none'; };

  const ensurePill = () => {
    if (pill) return pill;
    pill = document.createElement('button');
    pill.type = 'button';
    pill.className = 'reply-sel-pill';
    pill.setAttribute('aria-label', 'Reply to selected text');
    pill.innerHTML = '<span aria-hidden="true">↪</span> Reply';
    pill.style.display = 'none';
    // pointerdown + preventDefault: a normal click would clear the selection
    // (and on touch, dismiss it) before the handler could read it.
    const fire = (e) => {
      e.preventDefault();
      e.stopPropagation();
      const target = current;
      hide();
      if (target) onReply(target.msgId);
    };
    pill.addEventListener('pointerdown', fire);
    pill.addEventListener('mousedown', (e) => e.preventDefault());
    document.body.appendChild(pill);
    return pill;
  };

  const update = () => {
    timer = null;
    const sel = window.getSelection ? window.getSelection() : null;
    const target = selectionTarget(sel);
    if (!target) { hide(); return; }
    let rect = null;
    try {
      const range = sel.getRangeAt(sel.rangeCount - 1);
      const rects = range.getClientRects();
      rect = rects.length ? rects[rects.length - 1] : range.getBoundingClientRect();
    } catch (_) { rect = null; }
    if (!rect || (!rect.width && !rect.height)) { hide(); return; }
    const el = ensurePill();
    const pos = pillPosition(rect, window.innerWidth, window.innerHeight);
    el.style.left = `${pos.left}px`;
    el.style.top = `${pos.top}px`;
    el.style.display = 'inline-flex';
    current = target;
  };

  // Debounced: selectionchange fires continuously while dragging (and while
  // moving the iOS selection handles); show the pill once the drag settles.
  const schedule = () => { if (timer) clearTimeout(timer); timer = setTimeout(update, 220); };
  document.addEventListener('selectionchange', schedule);
  document.addEventListener('scroll', () => { if (current) schedule(); }, true);
  window.addEventListener('resize', hide);
}

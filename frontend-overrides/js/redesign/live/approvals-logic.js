// Pure Approval Inbox logic: no DOM, no fetch. Shared by live/approvals.js
// (wiring) and approvals-view.js (render); unit-tested by
// __tests__/approvals-logic.test.js.
//
// A proposal is the backend record from /api/approvals (backend/approvals.py).
// Everything the agent wrote (title, summary, draft) is rendered as TEXT via
// the caller-supplied `esc`, never as markup.

export const VISIBLE_CAP = 5;      // ADHD rule: no walls. Rest sits behind "show N more".
export const HISTORY_CAP = 50;

const KIND_LABEL = {
  message_send: 'Message', email_send: 'Email', post_publish: 'Publish',
  file_write: 'File write', spend: 'Spend', generic: 'Action',
};

export function kindLabel(kind) {
  return KIND_LABEL[kind] || 'Action';
}

export function firstLine(text) {
  for (const line of String(text == null ? '' : text).split('\n')) {
    if (line.trim()) return line.trim();
  }
  return '';
}

// "now", "4m", "3h", "2d" (same scale the inbox cards use).
export function ageLabel(ms, nowMs) {
  if (!Number.isFinite(ms)) return '';
  const mins = Math.floor(Math.max(0, nowMs - ms) / 60000);
  if (mins < 1) return 'now';
  if (mins < 60) return `${mins}m`;
  if (mins < 60 * 24) return `${Math.round(mins / 60)}h`;
  return `${Math.round(mins / (60 * 24))}d`;
}

// "expires in 3d" / "expires in 40m" / "expiring" once inside a minute.
export function expiryLabel(expiresMs, nowMs) {
  if (!Number.isFinite(expiresMs)) return '';
  const left = expiresMs - nowMs;
  if (left <= 60000) return 'expiring';
  const mins = Math.floor(left / 60000);
  if (mins < 60) return `expires in ${mins}m`;
  if (mins < 60 * 24) return `expires in ${Math.round(mins / 60)}h`;
  return `expires in ${Math.round(mins / (60 * 24))}d`;
}

export function riskClass(risk) {
  return risk === 'high' ? 'high' : risk === 'medium' ? 'medium' : 'low';
}

// The editable text of a proposal: Frank's edit wins over the agent's draft.
export function effectiveDraftText(p) {
  const d = (p && (p.edited_draft || p.draft)) || null;
  return d && typeof d.text === 'string' ? d.text : '';
}

export function hasDraft(p) {
  return !!(p && p.draft && typeof p.draft.text === 'string' && p.draft.text.length);
}

// Backend record -> render model. nowMs injected so tests are deterministic.
export function toCard(p, nowMs) {
  return {
    id: String(p.id),
    title: p.title || '(untitled)',
    summary: p.summary || '',
    source: p.source || '',
    kind: kindLabel(p.kind),
    risk: riskClass(p.risk),
    age: ageLabel(p.created_ms, nowMs),
    expiry: p.status === 'pending' ? expiryLabel(p.expires_ms, nowMs) : '',
    status: p.status || 'pending',
    draftText: effectiveDraftText(p),
    hasDraft: hasDraft(p),
    to: (p.draft && p.draft.to) || '',
    subject: (p.draft && p.draft.subject) || '',
    handler: p.handler && p.handler !== 'none' ? p.handler : '',
    edited: !!p.edited_draft,
    note: (p.decision && p.decision.note) || '',
    decidedAt: p.decision && Number.isFinite(p.decision.at_ms) ? p.decision.at_ms : p.updated_ms,
    result: p.result || '',
  };
}

// Visible slice + how many are folded. showAll lifts the cap.
export function visibleSlice(items, showAll, cap = VISIBLE_CAP) {
  const list = Array.isArray(items) ? items : [];
  if (showAll || list.length <= cap) return { shown: list, hidden: 0 };
  return { shown: list.slice(0, cap), hidden: list.length - cap };
}

// Outcome word for history rows. `executed` and `failed` are post-approval.
export function outcomeLabel(status) {
  switch (status) {
    case 'approved': return 'Approved';
    case 'executed': return 'Approved, sent';
    case 'failed': return 'Approved, send failed';
    case 'rejected': return 'Rejected';
    case 'expired': return 'Expired';
    default: return status || '';
  }
}

export function outcomeClass(status) {
  if (status === 'approved' || status === 'executed') return 'ok';
  if (status === 'failed') return 'bad';
  return 'mute';
}

// Approve body for the API: edited_draft only when the text actually changed.
export function approveBody(p, editedText, note) {
  const body = {};
  const trimmedNote = String(note || '').trim();
  if (trimmedNote) body.note = trimmedNote;
  if (typeof editedText === 'string' && editedText !== effectiveDraftText(p)) {
    body.edited_draft = { ...((p && p.draft) || {}), text: editedText };
  }
  return body;
}

// ---- card html -----------------------------------------------------------
// HTML-string render + data-act delegation, the same idiom as question-card.js.
// `esc` is passed in so this module stays DOM-free for node:test.
export function approvalCardHtml(card, esc, ui = {}) {
  const { editing = false, rejecting = false, draft = '', note = '', busy = false } = ui;
  const id = esc(card.id);
  const chips = `<span class="appr-chip appr-risk ${card.risk}">${esc(card.risk)} risk</span>`
    + `<span class="appr-chip">${esc(card.kind)}</span>`
    + (card.handler ? `<span class="appr-chip">${esc(card.handler)}</span>` : '');
  const meta = [card.source && `from ${card.source}`, card.age, card.expiry].filter(Boolean)
    .map((t) => esc(t)).join(' · ');
  const draftBlock = editing
    ? `<textarea class="appr-draft-edit" data-model="apprDraft" rows="6" aria-label="Edit draft">${esc(draft)}</textarea>`
    : card.hasDraft
      ? `<pre class="appr-draft">${esc(card.draftText)}</pre>`
      : '';
  const addr = (card.to || card.subject)
    ? `<div class="appr-addr">${card.to ? `to ${esc(card.to)}` : ''}${card.to && card.subject ? ' · ' : ''}${card.subject ? esc(card.subject) : ''}</div>`
    : '';
  let actions;
  if (busy) {
    actions = `<span class="appr-busy">Working...</span>`;
  } else if (editing) {
    actions = `<button type="button" class="btn-sm" data-act="apprApproveEdited" data-arg="${id}">Approve edited</button>`
      + `<button type="button" class="btn-sm ghost" data-act="apprCancel" data-arg="${id}">Cancel</button>`;
  } else if (rejecting) {
    actions = `<input type="text" class="appr-note" data-model="apprNote" placeholder="Why? (optional)" value="${esc(note)}" aria-label="Reject note">`
      + `<button type="button" class="btn-sm danger" data-act="apprRejectConfirm" data-arg="${id}">Reject</button>`
      + `<button type="button" class="btn-sm ghost" data-act="apprCancel" data-arg="${id}">Cancel</button>`;
  } else {
    actions = `<button type="button" class="btn-sm" data-act="apprApprove" data-arg="${id}">Approve</button>`
      + (card.hasDraft ? `<button type="button" class="btn-sm ghost" data-act="apprEdit" data-arg="${id}">Edit</button>` : '')
      + `<button type="button" class="btn-sm ghost" data-act="apprReject" data-arg="${id}">Reject</button>`;
  }
  return `<div class="inbox-card appr-card" data-appr-id="${id}">
    <div class="top"><span class="who">${esc(card.title)}</span><span class="ago">${meta}</span></div>
    <div class="appr-chips">${chips}</div>
    <div class="body appr-summary">${esc(card.summary)}</div>
    ${addr}${draftBlock}
    <div class="card-actions appr-actions">${actions}</div>
  </div>`;
}

export function historyRowHtml(card, esc, nowMs) {
  const when = ageLabel(card.decidedAt, nowMs);
  const tail = [card.note && `note: ${card.note}`, card.edited && 'edited', card.result].filter(Boolean)
    .map((t) => esc(t)).join(' · ');
  return `<div class="appr-hist-row">
    <span class="appr-hist-outcome ${outcomeClass(card.status)}">${esc(outcomeLabel(card.status))}</span>
    <span class="appr-hist-title">${esc(card.title)}</span>
    <span class="appr-hist-meta">${esc(card.source)}${when ? ` · ${when === 'now' ? 'just now' : `${esc(when)} ago`}` : ''}${tail ? ` · ${tail}` : ''}</span>
  </div>`;
}

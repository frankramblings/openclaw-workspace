// APPROVALS surface: the Approval Inbox (backend/approvals.py).
// Wires GET /api/approvals (pending + history) into state.live.approvals and
// exposes the card actions: approve, edit then approve, reject. Fails soft:
// load() throws on error, which leaves the surface on its error partial.
//
// UI state lives on the shared state object (apprEditing / apprRejecting /
// apprDraft / apprNote / apprShowAll / apprHistoryOpen / apprBusy) so desktop
// and mobile render from the same fields.

import { runtime } from './runtime.js';
import { apiGet, apiJson } from './api.js';
import { reload } from './index.js';
import { toCard, approveBody, HISTORY_CAP } from './approvals-logic.js';

export async function load(state) {
  const [pending, history] = await Promise.all([
    apiGet('/api/approvals?status=pending'),
    apiGet(`/api/approvals?status=history`),
  ]);
  const now = Date.now();
  const raw = (state.live.approvals && state.live.approvals.raw) || {};
  const nextRaw = {};
  for (const p of (pending && pending.items) || []) nextRaw[p.id] = p;
  state.live.approvals = {
    pending: ((pending && pending.items) || []).map((p) => toCard(p, now)),
    history: ((history && history.items) || []).slice(0, HISTORY_CAP).map((p) => toCard(p, now)),
    count: (pending && pending.count) || 0,
    raw: { ...raw, ...nextRaw },     // id -> backend record, for approveBody
  };
}

function toast(msg) {
  runtime.state.inboxToast = { msg, undoTs: null };
}

function clearUi(state) {
  state.apprEditing = null;
  state.apprRejecting = null;
  state.apprDraft = '';
  state.apprNote = '';
}

// Optimistic: drop the card now, re-render, then call the API, then reload.
async function decide(id, path, body) {
  const state = runtime.state;
  const live = state.live.approvals;
  const card = live && live.pending.find((c) => c.id === id);
  if (!card) return;
  state.apprBusy = id;
  runtime.render();
  try {
    await apiJson(path, body);
  } catch (e) {
    const status = e && e.body && e.body.status;
    toast(status ? `Already ${status}` : `Could not update: ${e.message || e}`);
  } finally {
    state.apprBusy = null;
    clearUi(state);
  }
  await reload('approvals');
  runtime.render();
}

export const actions = {
  apprApprove: (id) => {
    const p = runtime.state.live.approvals.raw[id];
    decide(id, `/api/approvals/${encodeURIComponent(id)}/approve`, approveBody(p, null, ''));
  },
  apprEdit: (id) => {
    const state = runtime.state;
    const card = state.live.approvals.pending.find((c) => c.id === id);
    state.apprRejecting = null;
    state.apprEditing = id;
    state.apprDraft = card ? card.draftText : '';
  },
  apprApproveEdited: (id) => {
    const state = runtime.state;
    const p = state.live.approvals.raw[id];
    decide(id, `/api/approvals/${encodeURIComponent(id)}/approve`, approveBody(p, state.apprDraft, ''));
  },
  apprReject: (id) => {
    const state = runtime.state;
    state.apprEditing = null;
    state.apprRejecting = id;
    state.apprNote = '';
  },
  apprRejectConfirm: (id) => {
    const state = runtime.state;
    const note = String(state.apprNote || '').trim();
    decide(id, `/api/approvals/${encodeURIComponent(id)}/reject`, note ? { note } : {});
  },
  apprCancel: () => { clearUi(runtime.state); },
  apprShowAll: () => { runtime.state.apprShowAll = true; },
  apprToggleHistory: () => { runtime.state.apprHistoryOpen = !runtime.state.apprHistoryOpen; },
};

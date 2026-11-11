// Approval Inbox surface (desktop renderer; the mobile shell reuses it inside
// its pushed More wrapper). Pure HTML-string render over state.live.approvals.
// All agent-written text goes through esc(); see live/approvals-logic.js.

import { I } from './icons.js';
import { esc, map, when } from './dom.js';
import { approvalCardHtml, historyRowHtml, visibleSlice } from './live/approvals-logic.js';

export function pendingApprovals(s) {
  return (s.live && s.live.approvals && s.live.approvals.pending) || [];
}

export function approvalsSurface(s, errorBlock, refreshBtn) {
  const live = s.live && s.live.approvals;
  const pending = pendingApprovals(s);
  const history = (live && live.history) || [];
  const { shown, hidden } = visibleSlice(pending, !!s.apprShowAll);
  const now = Date.now();
  const cards = map(shown, (c) => approvalCardHtml(c, esc, {
    editing: s.apprEditing === c.id,
    rejecting: s.apprRejecting === c.id,
    draft: s.apprEditing === c.id ? (s.apprDraft || '') : '',
    note: s.apprRejecting === c.id ? (s.apprNote || '') : '',
    busy: s.apprBusy === c.id,
  }));
  let body;
  if (s.loadError && s.loadError.approvals) body = errorBlock();
  else if (!live) body = `<div class="inbox-zero loading"><div class="d">Loading approvals...</div></div>`;
  else if (!pending.length) {
    body = `<div class="inbox-zero"><div class="ico">${I.check()}</div><div class="t">Nothing waiting</div><div class="d">New proposals land here and ping your phone.</div></div>`;
  } else {
    body = cards + when(hidden > 0,
      `<button type="button" class="btn-sm ghost appr-more" data-act="apprShowAll">Show ${hidden} more</button>`);
  }
  const hist = when(!!s.apprHistoryOpen, `
    <div class="appr-history">
      <div class="grp-label"><span class="lbl fyilbl">HISTORY</span><span class="n">${history.length}</span><div class="sect-divider"></div></div>
      ${history.length ? map(history, (c) => historyRowHtml(c, esc, now)) : `<div class="appr-hist-empty">No decisions yet.</div>`}
    </div>`);
  return `
  <div class="inbox-col appr-col" style="position:relative">
    <div class="inbox-head">
      <div class="row1">
        <span class="ttl">Approvals</span><span class="cnt">${pending.length} waiting</span>
        <div class="oc-spacer" style="flex:1"></div>
        <button class="btn-hist ocbtn${s.apprHistoryOpen ? ' on' : ''}" data-act="apprToggleHistory" title="Decided items">${I.clock(13)}<span>History</span></button>
        ${refreshBtn ? refreshBtn() : ''}
      </div>
    </div>
    <div class="inbox-scroll appr-scroll">
      ${body}
      ${hist}
    </div>
  </div>`;
}

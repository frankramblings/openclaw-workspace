// Task progress rows — inline live status for background jobs.
//
// Attribution rules (critical, learned the hard way):
//
//   1. Row ONLY appears in the chat/thread that started the task. Task files
//      carry a `sessionKey` like `agent:main:web-6b3ccecab880`. The workspace
//      chat stores its own client-side id in `localStorage.redesign.chat.activeId`
//      (the `6b3ccecab880` part). If `task.sessionKey` doesn't end with that
//      id, we skip the task entirely on this tab.
//
//   2. Row ONLY appears in the assistant bubble it was FIRST attached to. On
//      first successful injection we capture the DOM's client-side msg-id
//      (`live-<timestamp>`) into `state.domMsgId`. On subsequent polls we
//      look up by that captured id and NEVER fall back to "newest asst" —
//      that fallback is what caused done rows to jump into fresh replies.
//
//   3. Anti-flicker: single global MutationObserver on the chat root. When
//      the chat store re-renders the msg during Gary's tool calls, our node
//      gets nuked and re-injected within the same paint frame.

import { liveTurn } from './live/turn-ref.js';
import { dismissTask } from './live/task-feed.js';

const CHAT_ACTIVE_ID_LSKEY = 'redesign.chat.activeId';

function activeChatId() {
  try { return localStorage.getItem(CHAT_ACTIVE_ID_LSKEY) || ''; }
  catch { return ''; }
}

// task.sessionKey looks like `agent:main:web-<12hex>`; the trailing chunk is
// the workspace chat activeId. If it doesn't match this tab's active chat,
// the task belongs to a different thread — don't render it here.
function taskBelongsToThisChat(task) {
  const active = activeChatId();
  if (!active) return false;               // no active chat → can't attribute
  if (!task.sessionKey) return false;      // task not tagged → can't attribute
  return task.sessionKey.endsWith(active);
}

function hms(sec) {
  if (sec == null || sec !== sec || sec < 0) return '--:--';
  sec = Math.round(sec);
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = sec % 60;
  return h ? `${h}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`
           : `${m}:${String(s).padStart(2, '0')}`;
}

const KIND_COLOR = {
  render:  'var(--gold)',
  upload:  'var(--blue)',
  download:'var(--blue)',
  pull:    'var(--teal)',
  publish: 'var(--green)',
  export:  'var(--violet)',
  scan:    'var(--faint)',
  followup:'var(--teal)',
  auto:    'var(--amber)',
};

// Per-task state: taskId -> { row, refs, domMsgId }
// domMsgId is the client-side `data-msg-id` we pinned at first injection.
// Once set, we NEVER change it — the row lives in that specific bubble.
const _tasks = new Map();

// Pure template for the row's static skeleton. The only dynamic value is
// task.kind (agent-derived — written into share/tasks/<id>/progress.json by
// whatever wrote the task, see workspace_files.py `/api/tasks/active`), used
// here only as a lookup key into the hardcoded KIND_COLOR map — never
// interpolated as a raw string. An unrecognized/hostile task.kind can only
// ever select the map's own fixed values or the hardcoded fallback, so no
// attacker-controlled text ever reaches this innerHTML sink. All other task
// fields (label, detail, error, …) are rendered later via textContent in
// paint(), not through this template. Exported so the whitelist behavior can
// be pinned by a test without needing a DOM.
export function taskRowHtml(task) {
  const dotColor = Object.prototype.hasOwnProperty.call(KIND_COLOR, task.kind)
    ? KIND_COLOR[task.kind] : 'var(--faint)';
  return `
    <div class="task-head">
      <span class="task-dot" style="background:${dotColor}"></span>
      <span class="task-label shimmer"></span>
      <span class="task-badge"></span>
      <span class="task-oc-spacer"></span>
      <button type="button" class="task-dismiss" aria-label="Clear" title="Clear" hidden>Clear</button>
    </div>
    <div class="task-bar-wrap">
      <div class="task-fill">
        <div class="task-fill-shimmer"></div>
      </div>
    </div>
    <div class="task-meta">
      <span class="task-detail"></span>
      <span class="task-oc-spacer"></span>
      <span class="task-pct"></span>
      <span class="task-eta"></span>
      <span class="task-elapsed"></span>
      <span class="task-err"></span>
    </div>
  `;
}

// `interrupted` is its OWN outcome, never `failed`. It means "we lost track of
// this process; outcome unknown" — no exit status was ever observed, so
// inventing one is exactly the dishonesty this whole project exists to remove.
// It used to arrive only from sweep_boot(), where "interrupted by a backend
// restart" was at least approximately true and rare; the pid-confirmed-death
// sweeper made it the ROUTINE outcome of a process that simply went away, so
// both halves of the old copy ("✗ failed", "backend restart") became false.
// A row must also never overwrite the registry's own `error` text with a
// guess about why.
const SWEEPER_OWNED = new Set(['stalled', 'interrupted']);
export function statusFor(state) {
  if (state === 'running' || state === 'stalled') return 'running';
  if (state === 'done') return 'done';
  if (state === 'interrupted') return 'interrupted';
  return 'failed';
}

// The badge copy, as one pure function so the wording is pinnable by a test.
// `interrupted` deliberately reuses task_push._body's phrasing ("stopped;
// outcome unknown") — the banner and the row must never contradict each other,
// which they did while the push said "Lost track" and the row said "✗ failed".
export function badgeFor(status) {
  if (status === 'done') return '✓ done';
  if (status === 'failed') return '✗ failed';
  if (status === 'interrupted') return 'stopped · outcome unknown';
  return 'running';
}

// Which detail line the row shows. A sweeper-owned state means the PRODUCER
// stopped talking, so whatever its progress descriptor last said is stale by
// construction — the sweeper's own text ("no update in 4m", "lost track of
// this process; outcome unknown") is the honest one and wins.
export function rowDetail(task, leaf, terminal) {
  if (!terminal && !task._sweeperOwned && leaf && leaf.mode === 'indeterminate' && leaf.detail) {
    return leaf.detail;
  }
  return task.detail || '';
}

// Map a registry record to the native payload this module renders. Only
// taskfile + followup sources are in-chat rows (job-source = global overlay,
// research = research tab, pending = the ⏳ pill in chat.js).
export function nativeView(rec) {
  if (!rec || (rec.source !== 'taskfile' && rec.source !== 'followup')) return null;
  if (rec.source === 'followup') {
    return {
      id: rec.id, _recId: rec.id, label: rec.label || rec.id, kind: rec.kind === 'auto' ? 'auto' : 'followup',
      status: statusFor(rec.state), detail: rec.detail || '',
      error: rec.error || '',
      _sweeperOwned: SWEEPER_OWNED.has(rec.state),
      sessionKey: rec.session_key || '',
      // Running rows: elapsed is ticker-owned (tickElapsed) — a second
      // per-event formula here raced it and could flash "--:--" on negative
      // clock skew. Terminal rows keep a server-stamped created→updated
      // duration (skew-free) so the done row still shows how long it took.
      elapsed: rec.state === 'running' || !rec.created
        ? null
        : (rec.updated && rec.created ? Math.max(0, (rec.updated - rec.created) / 1000) : null),
      _recTurnId: rec.turn_id ?? null,
      _createdMs: rec.created || null,
    };
  }
  const native = (rec.extra && rec.extra.native) || null;
  if (!native || !native.id) return null;
  const sweeperOwned = SWEEPER_OWNED.has(rec.state);
  const out = { ...native, _recId: rec.id, status: statusFor(rec.state), _sweeperOwned: sweeperOwned,
                _recTurnId: rec.turn_id ?? null, _createdMs: rec.created || null };
  out.sessionKey = out.sessionKey || rec.session_key || '';
  // Backstop the error from the registry the same way sessionKey is (a
  // producer's terminal write can drop fields). Strictly a backstop: the
  // producer's own text always wins, and nothing is ever invented.
  if (!out.error && rec.error) out.error = rec.error;
  // The sweeper writes the only honest detail a silent-or-dead producer has
  // into rec.detail. Spreading extra.native alone dropped it, so "no update in
  // 4m" and "lost track of this process; outcome unknown" never reached a
  // taskfile row — the entire user-visible payoff of the `stalled` state was
  // invisible on exactly the render/upload pipeline rows this was built for.
  // A healthy row keeps the producer's own native detail.
  if (sweeperOwned && rec.detail) out.detail = rec.detail;
  return out;
}

// Live elapsed for rows whose clock is client-derived (followup/auto — their
// registry record only pushes events on STATE changes, so without this tick
// the "elapsed" read froze at whatever the last event computed; live-fire
// 2026-07-10 showed a permanent "elapsed 0:00"). Producer-timed kinds
// (taskfile natives carrying their own elapsed) stay authoritative.
export function tickElapsed(view, nowMs) {
  if (!view || view.status !== 'running') return null;
  if (view.kind !== 'followup' && view.kind !== 'auto') return null;
  if (view._createdMs == null) return null;
  return Math.max(0, (nowMs - view._createdMs) / 1000);
}

// True when the ticker — not this feed event's `task.elapsed` — owns the
// displayed elapsed value: no producer/terminal value present, but the
// ticker's own formula would return one. paint() uses this to skip writing
// refs.elapsed on a mid-run feed event (task.elapsed is null there by
// design, see nativeView above) so the ticker's live value isn't blanked
// for the ≤1s until the next tick repaints it.
export function tickerOwnsElapsed(task, nowMs) {
  return task.elapsed == null && tickElapsed(task, nowMs) != null;
}

// Deterministic bubble anchoring when the record carries the ledger turn_id
// and it matches the live turn; otherwise the legacy pin heuristic.
export function anchorMode(rec, liveTurnId) {
  return (rec && rec.turn_id != null && liveTurnId != null && rec.turn_id === liveTurnId)
    ? 'turn' : 'pin';
}

function clampPct(n) {
  if (n == null || n !== n) return 0;
  return Math.max(0, Math.min(100, n));
}

// A bar parked at zero looks like a measurement and is not one — it is
// exactly what the sixteen-hour zombie rows rendered. Zero and null both
// mean "no denominator yet", which is what the spinner already says.
const INDETERMINATE = { mode: 'indeterminate', pct: 0, showBar: false, showPct: false, detail: '' };

// The bar's shape for a row, as one pure function so the interrupted rule is
// pinnable without a DOM. done/failed fill the bar — the badge already carries
// the outcome. `interrupted` must NOT: we never saw the process finish, so a
// full bar would assert a completion we cannot confirm. It freezes at the last
// measurement actually taken (empty track when there never was one), and it
// never keeps the indeterminate marquee, which would read as "still working".
export function barFor(status, leaf) {
  const interrupted = status === 'interrupted';
  const terminal = status === 'done' || status === 'failed' || interrupted;
  const showBar = (terminal && !interrupted) || !!(leaf && leaf.showBar);
  const pct = (terminal && !interrupted) ? 100 : clampPct(leaf && leaf.pct);
  return { terminal, showBar, pct, indeterminate: !showBar && !interrupted };
}

// The whole "bar vs tracker" decision, as one pure function. The producer
// declares its shape via `task.progress.mode`; we never guess from the UI.
// A leaf is either a filling bar (determinate — it has a denominator) or an
// honest spinner (indeterminate — it doesn't). A `steps` task is just a list
// of phases whose active phase carries its own resolved leaf. Tasks with no
// `progress` field fall back to the legacy scalar `pct` so every producer
// already emitting bars (the live download) renders unchanged.
export function resolveProgress(task) {
  const p = task && task.progress;
  if (!p || !p.mode) {
    const pct = clampPct(task && task.pct);
    if (pct <= 0) return { ...INDETERMINATE };
    return { mode: 'determinate', pct, showBar: true, showPct: true };
  }
  if (p.mode === 'indeterminate') {
    return { ...INDETERMINATE, detail: p.detail || '' };
  }
  if (p.mode === 'steps') {
    const steps = (Array.isArray(p.steps) ? p.steps : []).map((s) => ({
      key: s.key, label: s.label || s.key, status: s.status || 'pending',
      inner: s.progress ? resolveProgress(s) : null,
    }));
    const active = p.active || (steps.find((s) => s.status === 'active') || {}).key || null;
    return { mode: 'steps', steps, active };
  }
  // Default leaf: determinate only when a real denominator exists.
  const total = Number(p.total) || 0;
  const done = Number(p.done) || 0;
  if (total <= 0) return { ...INDETERMINATE, detail: p.detail || '' };
  return { mode: 'determinate', pct: clampPct((done / total) * 100),
           showBar: true, showPct: true, eta: p.eta };
}

function escHtml(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

// Phase rail for a `steps` task. Status drives the dot styling; the STATUS
// value is whitelisted (never interpolated), and the producer-supplied label
// is HTML-escaped so hostile phase text can't reach the innerHTML sink — same
// discipline as taskRowHtml. Non-steps descriptors get no rail.
const STEP_STATUS = new Set(['done', 'active', 'pending', 'failed', 'skipped']);
export function stepsRailHtml(resolved) {
  if (!resolved || resolved.mode !== 'steps') return '';
  const dots = resolved.steps.map((s) => {
    const st = STEP_STATUS.has(s.status) ? s.status : 'pending';
    return `<span class="task-step ${st}"><span class="task-step-dot"></span>`
         + `<span class="task-step-label">${escHtml(s.label)}</span></span>`;
  }).join('');
  return `<div class="task-steps">${dots}</div>`;
}

function buildRow(task) {
  const row = document.createElement('div');
  row.className = 'task-row';
  row.setAttribute('data-task-id', task.id);
  row.innerHTML = taskRowHtml(task);
  const dismiss = row.querySelector('.task-dismiss');
  dismiss.addEventListener('click', (e) => {
    e.preventDefault();
    e.stopPropagation();
    dismissTask(dismiss._taskId);
  });
  return {
    row,
    refs: {
      label:   row.querySelector('.task-label'),
      dismiss: row.querySelector('.task-dismiss'),
      badge:   row.querySelector('.task-badge'),
      fill:    row.querySelector('.task-fill'),
      detail:  row.querySelector('.task-detail'),
      pct:     row.querySelector('.task-pct'),
      eta:     row.querySelector('.task-eta'),
      elapsed: row.querySelector('.task-elapsed'),
      err:     row.querySelector('.task-err'),
    },
  };
}

// Insert/update/remove the phase rail for a `steps` task. Lives just above the
// bar-wrap so the always-on rail frames the active phase's bar-or-spinner. Rail
// markup comes from the pure, tested stepsRailHtml(); non-steps tasks get none.
function syncRail(row, prog) {
  const existing = row.querySelector(':scope > .task-steps');
  if (!prog || prog.mode !== 'steps') { if (existing) existing.remove(); return; }
  const html = stepsRailHtml(prog);
  if (existing) { if (existing.outerHTML !== html) existing.outerHTML = html; return; }
  const wrap = row.querySelector('.task-bar-wrap');
  const rail = document.createElement('div');
  rail.className = 'task-steps';
  rail.innerHTML = stepsRailHtml(prog).replace(/^<div class="task-steps">|<\/div>$/g, '');
  if (wrap) row.insertBefore(rail, wrap); else row.appendChild(rail);
}

function paint(refs, row, task) {
  if (refs.label.textContent !== task.label) refs.label.textContent = task.label || task.id;
  refs.label.classList.toggle('shimmer', task.status === 'running');

  // A finished row (done / failed / stopped·outcome-unknown) can be cleared by
  // hand; a running row never offers it. The id is the REGISTRY id (`_recId`),
  // which for taskfile rows differs from the producer's native id.
  const finished = task.status === 'done' || task.status === 'failed' || task.status === 'interrupted';
  refs.dismiss.hidden = !finished;
  refs.dismiss._taskId = task._recId || task.id;

  const badge = badgeFor(task.status);
  if (refs.badge.textContent !== badge) refs.badge.textContent = badge;
  refs.badge.className = 'task-badge ' + task.status;

  row.classList.toggle('task-done',        task.status === 'done');
  row.classList.toggle('task-failed',      task.status === 'failed');
  row.classList.toggle('task-interrupted', task.status === 'interrupted');
  row.classList.toggle('task-running',     task.status === 'running');

  // The dumb switch: the producer's `progress` descriptor (or legacy `pct`)
  // is resolved once, then rendered by mode. Nothing here guesses shape.
  const prog = resolveProgress(task);
  syncRail(row, prog);
  // For a `steps` task the ACTIVE phase's leaf drives the bar/spinner; a plain
  // task drives it directly. A terminal task (done/failed) always shows a full
  // bar — the badge already carries the outcome.
  const leaf = prog.mode === 'steps'
    ? ((prog.steps.find((s) => s.key === prog.active) || {}).inner || { mode: 'indeterminate', detail: '' })
    : prog;
  const { terminal, showBar, pct, indeterminate } = barFor(task.status, leaf);
  const running = task.status === 'running';

  refs.fill.style.width = showBar ? pct.toFixed(1) + '%' : '0%';
  refs.fill.className = 'task-fill ' + task.status + (indeterminate ? ' indeterminate' : '');

  const leafDetail = rowDetail(task, leaf, terminal);
  const seg = task.segText ? ` · ${task.segText}` : '';
  const detailText = leafDetail + seg;
  if (refs.detail.textContent !== detailText) refs.detail.textContent = detailText;

  // Percent only when we have a real denominator (determinate leaf, running).
  const pctText = (running && showBar && leaf.showPct) ? `${Math.round(pct)}%` : '';
  if (refs.pct.textContent !== pctText) refs.pct.textContent = pctText;

  const etaVal = leaf.eta != null ? leaf.eta : task.eta;
  const etaText = running && showBar && etaVal != null
    ? `eta ${hms(etaVal)}` : '';
  if (refs.eta.textContent !== etaText) refs.eta.textContent = etaText;

  // Mid-run ticker-owned view: task.elapsed is null by design (see nativeView)
  // and the 1s ticker is already writing refs.elapsed directly — leave it
  // alone here so a feed event doesn't blank it for the ≤1s until the next
  // tick repaints it.
  if (!tickerOwnsElapsed(task, Date.now())) {
    const elapsedText = task.elapsed != null ? `elapsed ${hms(task.elapsed)}` : '';
    if (refs.elapsed.textContent !== elapsedText) refs.elapsed.textContent = elapsedText;
  }

  // An interrupted row shows the registry's error only if the registry
  // actually has one — it never gets a substitute sentence invented for it,
  // and never the word "failed".
  const errText = task.status === 'failed' ? (task.error || 'failed')
                : task.status === 'interrupted' ? (task.error || '')
                : '';
  if (refs.err.textContent !== errText) refs.err.textContent = errText;
}

// Look up the assistant bubble for a task. Prefer the pinned client-side id.
// On first pin, use "newest .msg-asst on screen" as a heuristic (that IS
// the bubble Gary is working in when the task starts). After that first
// pin, we NEVER re-choose — no fallback that could steal into a new reply.
function findMsgEl(state) {
  if (state.domMsgId) {
    return document.querySelector(`[data-msg-id="${CSS.escape(state.domMsgId)}"]`);
  }
  const asst = document.querySelectorAll('.msg-asst[data-msg-id], .m-msg-asst[data-msg-id]');
  return asst.length ? asst[asst.length - 1] : null;
}

function findOrMakeSpine(msgEl) {
  let spine = msgEl.querySelector('.act-spine');
  if (spine) return { spine, synthesized: false };
  let wrap = msgEl.querySelector('.act-wrap');
  if (!wrap) {
    wrap = document.createElement('div');
    wrap.className = 'act-wrap task-only';
    const body = msgEl.querySelector('.msg-body, .m-md');
    if (body) body.insertBefore(wrap, body.firstChild);
    else msgEl.insertBefore(wrap, msgEl.firstChild);
  }
  spine = document.createElement('div');
  spine.className = 'act-spine task-spine';
  wrap.appendChild(spine);
  return { spine, synthesized: true };
}

let _globalObs = null;

// The live progress bars mount into the top status dock (the same pinned zone
// as the working banner and the plan/step tracker), NOT inside the message
// bubble. Tasks are already scoped to the active chat by taskBelongsToThisChat,
// so a single dock-level rows container is the right home. Returns null until
// the dock exists in the DOM (the 1s ticker retries).
function dockRowsContainer() {
  const dock = document.querySelector('.oc-status-dock, .m-status-dock');
  if (!dock) return null;
  let c = dock.querySelector(':scope > .oc-task-rows');
  if (!c) {
    c = document.createElement('div');
    c.className = 'oc-task-rows';
    dock.appendChild(c); // below the working banner + strip already in the dock
  }
  return c;
}

function reinjectAll() {
  const c = dockRowsContainer();
  if (!c) return;                          // dock gone (re-render) — retry next tick
  for (const [, state] of _tasks) {
    if (state.row.parentNode !== c || !document.body.contains(state.row)) {
      c.appendChild(state.row);
    }
  }
}

function ensureGlobalObserver() {
  if (_globalObs) return;
  const root = document.querySelector('.chat, .live-chat, .thread, main') || document.body;
  _globalObs = new MutationObserver(() => {
    if (_tasks.size === 0) return;
    reinjectAll();
  });
  _globalObs.observe(root, { childList: true, subtree: true });
}

function renderOrUpdateRow(task) {
  let state = _tasks.get(task.id);
  if (!state) {
    // FIRST OBSERVATION RULE: only start tracking a task if we see it while
    // it's still running. If the first time this tab sees the task it's
    // already done/failed, skip it entirely. This closes the "thread-switch
    // flash" bug: during the ~1s DOM swap between threads, localStorage's
    // activeId updates first — a poll fired in that gap would otherwise pin
    // a stale "newest asst" from the outgoing thread. If we never watched
    // it run, we don't get a row.
    if (task.status !== 'running') return;

    const built = buildRow(task);
    state = { row: built.row, refs: built.refs, domMsgId: null };
    _tasks.set(task.id, state);
    ensureGlobalObserver();
  }
  // Mount into the top status dock. Until the dock is in the DOM (e.g. a
  // thread switch mid-render), park the view and let the 1s ticker retry.
  const c = dockRowsContainer();
  if (!c) {
    state.view = task;
    return;
  }
  if (state.row.parentNode !== c) c.appendChild(state.row);
  state.mounted = true;
  paint(state.refs, state.row, task);
  state.view = task;
}

function reap(activeIds) {
  for (const [id, state] of Array.from(_tasks.entries())) {
    if (activeIds.has(id)) continue;
    if (state.row.parentNode) state.row.parentNode.removeChild(state.row);
    _tasks.delete(id);
  }
  if (_tasks.size === 0 && _globalObs) {
    _globalObs.disconnect();
    _globalObs = null;
  }
}

import { subscribeTasks } from './live/task-feed.js';

function applyFeed(records) {
  const mine = [];
  for (const rec of records) {
    const v = nativeView(rec);
    if (v && taskBelongsToThisChat(v)) mine.push(v);
  }
  const active = new Set();
  for (const t of mine) {
    if (!t.id) continue;
    active.add(t.id);
    renderOrUpdateRow(t);
  }
  reap(active);
}

let _elapsedTimer = null;
function startElapsedTicker() {
  if (_elapsedTimer) return;
  _elapsedTimer = setInterval(() => {
    for (const [, state] of _tasks) {
      // A row parked because the dock wasn't in the DOM yet (see the no-dock
      // branch in renderOrUpdateRow) retries every tick instead of waiting on
      // the next feed event — it appears within ~1s of the dock rendering.
      if (!state.mounted && state.view) renderOrUpdateRow(state.view);

      const secs = tickElapsed(state.view, Date.now());
      if (secs == null || !state.refs) continue;
      const text = `elapsed ${hms(secs)}`;
      if (state.refs.elapsed.textContent !== text) state.refs.elapsed.textContent = text;
    }
  }, 1000);
  if (_elapsedTimer && typeof _elapsedTimer.unref === 'function') _elapsedTimer.unref();
}

let _started = false;
export function startTaskRows() {
  if (_started) return;
  _started = true;
  subscribeTasks(applyFeed);
  startElapsedTicker();
}

if (typeof window !== 'undefined') {
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', startTaskRows);
  } else {
    startTaskRows();
  }
}

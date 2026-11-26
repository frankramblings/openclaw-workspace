// Live Jobs overlay — Layer 3 of the Live Jobs design.
// docs/superpowers/specs/2026-06-30-workspace-live-jobs-design.md
//
// A self-contained progress overlay: it injects its own CSS + container onto
// <body>, subscribes to the shared task feed (task-feed.js — one transport
// stream for the whole app), keeps a jobs array, and renders live progress
// bars imperatively. It is deliberately DECOUPLED from the SPA's render()
// cycle so a chat re-render can never destroy or duplicate it.
//
// UX:
//   * A compact "N running" badge lives in the chat header (the .lj-slot span
//     rendered by the chat head, desktop and mobile). It is part of the layout,
//     so it never sits on top of other click/touch targets. Visible only when
//     >=1 job exists; hides ~4s after the last job finishes. On surfaces with no
//     chat header it falls back to a small fixed top-right pill.
//   * Tapping the badge opens a dropdown with the job bars, anchored under the
//     badge. Closed by default; closes on outside tap or Escape.
//   * Bars for the currently-open chat thread get an accent rail; jobs from
//     other threads are dimmed but still listed (so Frank always sees every
//     process, which was the whole point).
//   * done -> green check, failed -> red + error, stalled -> amber "no update".
//
// Fail-soft: transport (reconnect/backoff/fallback poll) lives in task-feed.js;
// a bad record is simply excluded here.

import { runtime } from './runtime.js';
import { subscribeTasks } from './task-feed.js';

const FADE_AFTER_MS = 4000;      // collapse the panel this long after it empties

let els = null;                  // { root (dropdown), badge, list }
let jobs = [];                   // latest native-shaped job list from the feed
let emptySince = 0;
let pollTimer = null;
let fadeTimer = null;            // single re-render scheduled at the empty-panel TTL boundary

// ---- formatting -----------------------------------------------------------

function fmtBytes(n) {
  if (n == null) return '';
  const u = ['B', 'KB', 'MB', 'GB', 'TB'];
  let i = 0, v = n;
  while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
  return `${v >= 100 || i === 0 ? Math.round(v) : v.toFixed(1)} ${u[i]}`;
}

function fmtRate(bps) {
  if (!bps || bps <= 0) return '';
  return `${fmtBytes(bps)}/s`;
}

function fmtEta(s) {
  if (s == null || s < 0) return '';
  s = Math.round(s);
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60), ss = s % 60;
  if (m < 60) return `${m}m ${String(ss).padStart(2, '0')}s`;
  const h = Math.floor(m / 60);
  return `${h}h ${String(m % 60).padStart(2, '0')}m`;
}

// Exported for tests. Escapes quotes too — labels/details land in title="…"
// attributes, and they originate from agent-written progress.json files.
export function esc(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

function kindIcon(kind) {
  switch (kind) {
    case 'download': return '⬇';
    case 'upload': return '⬆';
    case 'verify': return '✓';
    case 'render': return '🎬';
    case 'build': return '🔧';
    default: return '⏳';
  }
}

// ---- DOM setup ------------------------------------------------------------

const CSS = `
.lj-slot{display:contents}
#lj-badge{display:none;flex:none;align-items:center;gap:6px;padding:4px 10px;border-radius:999px;cursor:pointer;
  user-select:none;-webkit-tap-highlight-color:transparent;font:12px/1.2 var(--font,system-ui,sans-serif);white-space:nowrap;
  background:transparent;border:1px solid var(--border,var(--bd,rgba(127,127,127,.28)));color:var(--text,var(--fg,#e8e8ea))}
#lj-badge.on{display:inline-flex}
#lj-badge.floating{position:fixed;top:calc(env(safe-area-inset-top,0px) + 8px);right:10px;z-index:6000;
  background:var(--panel,rgba(30,30,34,.92));box-shadow:0 4px 16px rgba(0,0,0,.28);backdrop-filter:blur(8px)}
#lj-badge .lj-dot{width:7px;height:7px;border-radius:50%;background:var(--accent,#5b9dff);
  box-shadow:0 0 0 0 var(--accent,#5b9dff);animation:lj-pulse 1.6s infinite}
#lj-badge.idle .lj-dot{background:var(--muted,#8a8a90);animation:none}
#lj-badge.open{border-color:var(--accent,#5b9dff)}
@keyframes lj-pulse{0%{box-shadow:0 0 0 0 rgba(91,157,255,.5)}70%{box-shadow:0 0 0 6px rgba(91,157,255,0)}100%{box-shadow:0 0 0 0 rgba(91,157,255,0)}}
#live-jobs{position:fixed;z-index:6000;width:340px;max-width:calc(100vw - 20px);max-height:60vh;overflow-y:auto;
  display:none;flex-direction:column;gap:6px;font:13px/1.35 var(--font,system-ui,sans-serif);
  overscroll-behavior:contain;-webkit-overflow-scrolling:touch}
#live-jobs.open{display:flex}
#live-jobs .lj-list{display:flex;flex-direction:column;gap:6px}
#live-jobs .lj-job{background:var(--panel,rgba(30,30,34,.97));border:1px solid var(--border,rgba(127,127,127,.24));
  border-left:2px solid var(--border,rgba(127,127,127,.24));border-radius:10px;padding:9px 11px;
  box-shadow:0 4px 16px rgba(0,0,0,.26);color:var(--text,#e8e8ea);
  transition:opacity .5s ease}
#live-jobs .lj-job.mine{border-left-color:var(--accent,#5b9dff)}
#live-jobs .lj-job.done{border-left-color:#3fbf6f}
#live-jobs .lj-job.failed{border-left-color:#e5534b}
#live-jobs .lj-job.stalled{border-left-color:#d8a24a}
/* interrupted = outcome unknown, NOT a failure: neutral grey, never the red. */
#live-jobs .lj-job.interrupted{border-left-color:#8a8a90}
#live-jobs .lj-job.fading{opacity:0}
#live-jobs .lj-top{display:flex;align-items:baseline;gap:6px;margin-bottom:5px}
#live-jobs .lj-icon{flex:none;opacity:.8}
#live-jobs .lj-label{flex:1;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#live-jobs .lj-pct{flex:none;font-variant-numeric:tabular-nums;color:var(--muted,#a2a2a8);font-size:12px}
#live-jobs .lj-track{height:5px;border-radius:3px;background:var(--border,rgba(127,127,127,.22));overflow:hidden}
#live-jobs .lj-fill{height:100%;width:0;border-radius:3px;background:var(--accent,#5b9dff);transition:width .4s ease}
#live-jobs .lj-job.done .lj-fill{background:#3fbf6f}
#live-jobs .lj-job.failed .lj-fill{background:#e5534b}
#live-jobs .lj-job.interrupted .lj-fill{background:#8a8a90}
#live-jobs .lj-track.indet .lj-fill{width:35%;animation:lj-indet 1.3s ease-in-out infinite}
@keyframes lj-indet{0%{margin-left:-35%}100%{margin-left:100%}}
#live-jobs .lj-meta{display:flex;gap:8px;margin-top:5px;color:var(--muted,#9a9aa0);font-size:11.5px;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#live-jobs .lj-meta .lj-detail{flex:1;overflow:hidden;text-overflow:ellipsis}
#live-jobs .lj-err{color:#e5847e;font-size:11.5px;margin-top:4px;white-space:normal}
@media (max-width:720px){#lj-badge .lj-word{display:none}#lj-badge{padding:4px 9px}}
`;

function ensureDom() {
  if (els) return els;
  const style = document.createElement('style');
  style.id = 'live-jobs-css';
  style.textContent = CSS;
  document.head.appendChild(style);

  // Dropdown (job bars). Closed by default; anchored under the badge on open.
  const root = document.createElement('div');
  root.id = 'live-jobs';
  root.innerHTML = '<div class="lj-list"></div>';
  document.body.appendChild(root);

  // Badge. Adopted into the header's .lj-slot by placeBadge(); until a slot
  // exists (or on surfaces without a chat header) it floats top-right.
  const badge = document.createElement('div');
  badge.id = 'lj-badge';
  badge.className = 'idle';
  badge.setAttribute('role', 'button');
  badge.setAttribute('tabindex', '0');
  badge.innerHTML = '<span class="lj-dot"></span><span class="lj-badge-text"><span class="lj-n"></span><span class="lj-word"></span></span>';
  document.body.appendChild(badge);

  badge.addEventListener('click', (e) => { e.stopPropagation(); setOpen(!root.classList.contains('open')); });
  badge.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); setOpen(!root.classList.contains('open')); }
  });
  document.addEventListener('pointerdown', (e) => {
    if (!root.classList.contains('open')) return;
    if (root.contains(e.target) || badge.contains(e.target)) return;
    setOpen(false);
  }, true);
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') setOpen(false); });
  window.addEventListener('resize', positionPanel);

  els = { root, badge, list: root.querySelector('.lj-list') };

  // The SPA re-renders the header (and its slot) wholesale; re-adopt the badge
  // whenever a fresh, empty slot shows up. Cheap: one querySelector per batch.
  if (typeof MutationObserver !== 'undefined') {
    new MutationObserver(placeBadge).observe(document.body, { childList: true, subtree: true });
  }
  placeBadge();
  return els;
}

function placeBadge() {
  if (!els) return;
  const { badge } = els;
  const slot = document.querySelector('.lj-slot');
  if (slot) {
    if (badge.parentNode !== slot) { slot.appendChild(badge); badge.classList.remove('floating'); positionPanel(); }
  } else if (badge.parentNode !== document.body) {
    document.body.appendChild(badge);
    badge.classList.add('floating');
    positionPanel();
  } else if (!badge.classList.contains('floating')) {
    badge.classList.add('floating');
  }
}

function setOpen(open) {
  if (!els) return;
  els.root.classList.toggle('open', !!open);
  els.badge.classList.toggle('open', !!open);
  els.badge.setAttribute('aria-expanded', open ? 'true' : 'false');
  if (open) positionPanel();
}

function positionPanel() {
  if (!els || !els.root.classList.contains('open')) return;
  const r = els.badge.getBoundingClientRect();
  const top = Math.round(r.bottom + 8);
  const st = els.root.style;
  st.top = `${top}px`;
  st.bottom = 'auto';
  if (window.innerWidth <= 720) {
    st.left = '10px'; st.right = '10px'; st.width = 'auto';
  } else {
    st.left = 'auto'; st.width = '';
    st.right = `${Math.max(8, Math.round(window.innerWidth - r.right))}px`;
  }
  st.maxHeight = `${Math.max(160, window.innerHeight - top - 16)}px`;
}

// ---- render ---------------------------------------------------------------

function currentThread() {
  try { return runtime?.state?.live?.chat?.activeId || null; } catch (_) { return null; }
}

// Exported for node:test — the interrupted row's copy is a correctness claim,
// not decoration, so it is pinned by a test rather than eyeballed.
export function jobHtml(j, mine) {
  const cls = ['lj-job'];
  if (j.status === 'done') cls.push('done');
  else if (j.status === 'failed') cls.push('failed');
  else if (j.status === 'interrupted') cls.push('interrupted');
  else if (j.stalled) cls.push('stalled');
  if (mine) cls.push('mine');

  const indet = j.status === 'running' && (j.pct == null);
  // Never fill an interrupted bar to 100%: we did not see it finish. It stays
  // frozen at the last measurement we actually took.
  const pct = j.status === 'done' ? 100 : (j.pct != null ? j.pct : 0);
  const pctLabel = j.status === 'done' ? '✓'
    : j.status === 'failed' ? '✕'
    : j.status === 'interrupted' ? '—'
    : (j.pct != null ? `${Math.round(j.pct)}%` : '');

  const bytes = (j.bytesDone != null && j.bytesTotal)
    ? `${fmtBytes(j.bytesDone)} / ${fmtBytes(j.bytesTotal)}`
    : (j.bytesDone != null ? fmtBytes(j.bytesDone) : '');
  const metaBits = [];
  if (j.status === 'running') {
    if (bytes) metaBits.push(bytes);
    const r = fmtRate(j.rate); if (r) metaBits.push(r);
    const e = fmtEta(j.eta); if (e) metaBits.push('ETA ' + e);
    if (j.stalled) metaBits.length = 0, metaBits.push(`no update in ${j.stalled}s`);
  } else if (j.status === 'interrupted') {
    // Same wording as task_push._body and the in-chat row's badge, so the
    // banner, the chat row and the overlay can never contradict each other.
    metaBits.push('stopped · outcome unknown');
  }

  const meta = (metaBits.length || j.detail)
    ? `<div class="lj-meta">${metaBits.map(esc).join(' · ')}${
        j.detail ? `<span class="lj-detail" title="${esc(j.detail)}">${metaBits.length ? ' · ' : ''}${esc(j.detail)}</span>` : ''}</div>`
    : '';
  const err = j.status === 'failed' && j.error ? `<div class="lj-err">${esc(j.error)}</div>` : '';

  return `<div class="${cls.join(' ')}" data-id="${esc(j.id)}">
    <div class="lj-top">
      <span class="lj-icon">${kindIcon(j.kind)}</span>
      <span class="lj-label" title="${esc(j.label)}">${esc(j.label)}</span>
      <span class="lj-pct">${pctLabel}</span>
    </div>
    <div class="lj-track${indet ? ' indet' : ''}"><div class="lj-fill" style="width:${pct}%"></div></div>
    ${meta}${err}
  </div>`;
}

// Pure decision for the "empty panel" auto-collapse timer — DOM-free so it's
// unit-testable without a document (see __tests__/jobs-fade-timer.test.js).
// render() is the only caller: it owns emptySince/fadeTimer and applies the
// side effects (hiding the panel, scheduling/clearing the timeout).
export function fadeDecision({ emptySince, now, hasTimer, ttlMs = FADE_AFTER_MS }) {
  const since = emptySince || now;
  const elapsed = now - since;
  if (elapsed >= ttlMs) return { emptySince: since, hide: true, scheduleMs: null };
  return { emptySince: since, hide: false, scheduleMs: hasTimer ? null : (ttlMs - elapsed) };
}

// Pure id-set diff between the previous render's job list and the next one.
// render() uses this to patch only what changed instead of replacing every
// row on every tick — DOM-free so it's unit-testable without a document.
export function diffJobIds(prevIds, nextJobs) {
  const nextIds = nextJobs.map((j) => j.id);
  const prevSet = new Set(prevIds);
  const nextSet = new Set(nextIds);
  return {
    toAdd: nextIds.filter((id) => !prevSet.has(id)),
    toRemove: prevIds.filter((id) => !nextSet.has(id)),
    toKeep: nextIds.filter((id) => prevSet.has(id)),
  };
}

function render() {
  const { root, badge, list } = ensureDom();
  const running = jobs.filter((j) => j.status === 'running');
  const has = jobs.length > 0;

  if (has) {
    emptySince = 0;
    if (fadeTimer) { clearTimeout(fadeTimer); fadeTimer = null; }
    badge.classList.add('on');
  } else if (badge.classList.contains('on')) {
    // Once the job list empties out, nothing necessarily calls render() again
    // (subscribeTasks only re-fires on a real feed change, and the registry's
    // own prune timer only notifies when pruning actually changes the map —
    // it goes silent once there's nothing left to prune). Without this, the
    // last terminal job disappearing leaves an empty "Jobs" pill on screen
    // forever. Schedule ONE re-render right at the TTL boundary so the fade
    // always finishes; guarded via fadeTimer so overlapping renders during
    // the wait can't stack a second timer.
    const d = fadeDecision({ emptySince, now: Date.now(), hasTimer: !!fadeTimer });
    emptySince = d.emptySince;
    if (d.hide) {
      badge.classList.remove('on');
      setOpen(false);
      if (fadeTimer) { clearTimeout(fadeTimer); fadeTimer = null; }
    } else if (d.scheduleMs != null) {
      fadeTimer = setTimeout(() => { fadeTimer = null; render(); }, d.scheduleMs);
      if (fadeTimer && typeof fadeTimer.unref === 'function') fadeTimer.unref(); // node tests: don't hold the loop
    }
  }

  const n = running.length;
  badge.classList.toggle('idle', n === 0);
  badge.querySelector('.lj-n').textContent = n > 0 ? String(n) : (has ? '\u2713' : '');
  badge.querySelector('.lj-word').textContent = n > 0 ? ' running' : (has ? ' Jobs done' : 'Jobs');
  badge.setAttribute('aria-label', n > 0 ? `${n} running. Show jobs` : 'Jobs finished. Show jobs');
  placeBadge();
  positionPanel();

  const cur = currentThread();
  const byId = new Map(jobs.map((j) => [j.id, j]));
  const prevIds = Array.from(list.children).map((el) => el.getAttribute('data-id'));
  const diff = diffJobIds(prevIds, jobs);

  // Track mounted nodes by id as we mutate, so the reorder pass below
  // doesn't need to re-walk the DOM. (Not `list.querySelector('[data-id="..."]')`
  // with `CSS.escape` per id: this module already has a module-scope `const
  // CSS = ...` — the injected stylesheet string, above — so a bare `CSS`
  // reference here would resolve to that string, not the global CSS object,
  // and `CSS.escape` would throw.)
  const elById = new Map();
  for (const el of list.children) elById.set(el.getAttribute('data-id'), el);

  for (const id of diff.toRemove) {
    const el = elById.get(id);
    if (el) { el.remove(); elById.delete(id); }
  }
  for (const id of diff.toAdd) {
    const j = byId.get(id);
    const mine = j.thread && cur && j.thread === cur;
    const wrap = document.createElement('div');
    wrap.innerHTML = jobHtml(j, mine);
    const el = wrap.firstElementChild;
    list.appendChild(el);
    elById.set(id, el);
  }
  for (const id of diff.toKeep) {
    const j = byId.get(id);
    const mine = j.thread && cur && j.thread === cur;
    const el = elById.get(id);
    if (!el) continue;
    // Existing node: patch it in place so .lj-fill's width transition and the
    // indeterminate marquee animation both keep running instead of
    // restarting on every tick.
    const wrap = document.createElement('div');
    wrap.innerHTML = jobHtml(j, mine);
    const next = wrap.firstElementChild;

    el.className = next.className;

    const nextIcon = next.querySelector('.lj-icon');
    const elIcon = el.querySelector('.lj-icon');
    if (nextIcon && elIcon) elIcon.innerHTML = nextIcon.innerHTML;

    const nextLabel = next.querySelector('.lj-label');
    const elLabel = el.querySelector('.lj-label');
    if (nextLabel && elLabel) {
      elLabel.innerHTML = nextLabel.innerHTML;
      elLabel.title = nextLabel.getAttribute('title') || '';
    }

    const nextPct = next.querySelector('.lj-pct');
    const elPct = el.querySelector('.lj-pct');
    if (nextPct && elPct) elPct.textContent = nextPct.textContent;

    const nextTrack = next.querySelector('.lj-track');
    const elTrack = el.querySelector('.lj-track');
    if (nextTrack && elTrack) {
      elTrack.className = nextTrack.className;
      const nextFill = nextTrack.querySelector('.lj-fill');
      const elFill = elTrack.querySelector('.lj-fill');
      if (nextFill && elFill) elFill.style.width = nextFill.style.width;
    }

    const nextMeta = next.querySelector('.lj-meta');
    const elMeta = el.querySelector('.lj-meta');
    const elErrForMeta = el.querySelector('.lj-err');
    if (nextMeta && elMeta) elMeta.innerHTML = nextMeta.innerHTML;
    else if (nextMeta && !elMeta) {
      // .lj-err always comes after .lj-meta in jobHtml()'s output — insert
      // before it (if present) so a meta line added on a later tick doesn't
      // land after an error line that already existed.
      if (elErrForMeta) elErrForMeta.insertAdjacentHTML('beforebegin', nextMeta.outerHTML);
      else el.insertAdjacentHTML('beforeend', nextMeta.outerHTML);
    } else if (!nextMeta && elMeta) elMeta.remove();

    const nextErr = next.querySelector('.lj-err');
    const elErr = el.querySelector('.lj-err');
    if (nextErr && elErr) elErr.innerHTML = nextErr.innerHTML;
    else if (nextErr && !elErr) el.insertAdjacentHTML('beforeend', nextErr.outerHTML);
    else if (!nextErr && elErr) elErr.remove();
  }
  // Reorder to match `jobs`' order. appendChild on an already-mounted child
  // just moves it, so this is cheap and doesn't disturb the nodes patched
  // above (their transitions/animations keep running through the move).
  for (const j of jobs) {
    const el = elById.get(j.id);
    if (el) list.appendChild(el);
  }
}

// ---- feed -------------------------------------------------------------

// Registry records → the native job array render() was built against.
// Rows that are NOT bin/job records: observed processes, systemd units and
// bin/task files. The in-chat dock only shows rows whose session matches the
// open thread and only if it saw them running, so a detached job (no session,
// the normal case for systemd-run) or one finished while another thread was
// open had no surface at all. This overlay is the one global, thread-proof
// surface, so it carries them.
//
// A running row older than this is infrastructure (a VM, a daemon), not a job
// somebody is waiting on; listing it would bury the real ones. Terminal rows
// are never aged out here: the feed's own budget owns their lifetime.
export const LONG_LIVED_MS = 24 * 3600 * 1000;

function unitName(unit) {
  return String(unit || '').replace(/\.service$/, '');
}

export function detachedJob(rec, nowMs = Date.now()) {
  const live = rec.state === 'running' || rec.state === 'stalled';
  if (live && rec.created && nowMs - rec.created > LONG_LIVED_MS) return null;
  const extra = rec.extra || {};
  const native = extra.native || {};
  let label = String(rec.label || native.label || '');
  if (rec.source === 'observed') {
    label = extra.unit ? unitName(extra.unit)
      : label.replace(/^\S*bash -lc\s+/, '').replace(/^["']|["']$/g, '').replace(/\s+/g, ' ');
  }
  label = label.slice(0, 70) || String(rec.id);
  const j = {
    id: rec.id, label, kind: native.kind || 'generic',
    pct: rec.pct != null ? rec.pct : null, eta: rec.eta,
    detail: rec.detail || '', error: rec.error || '',
  };
  if (rec.state === 'stalled') {
    j.status = 'running';
    j.stalled = Math.max(1, Math.round((nowMs - (rec.updated || nowMs)) / 1000));
  } else if (rec.state === 'interrupted') j.status = 'interrupted';
  else j.status = rec.state === 'done' ? 'done' : rec.state === 'failed' ? 'failed' : 'running';
  return j;
}

export function overlayJobs(records) {
  const out = [];
  for (const rec of (records || [])) {
    if (!rec) continue;
    if (rec.source !== 'job') {
      const d = detachedJob(rec);
      if (d) out.push(d);
      continue;
    }
    const native = (rec.extra && rec.extra.native) || null;
    if (!native || !native.id) continue;
    const j = { ...native };
    if (rec.state === 'stalled') {
      j.status = 'running';
      // Real staleness: registry records carry the file's last-update epoch
      // (seconds); the old server route computed this at read time.
      const upd = rec.extra && rec.extra.updated_epoch;
      j.stalled = j.stalled || (upd ? Math.max(1, Math.round(Date.now() / 1000 - upd)) : 1);
    }
    // `interrupted` is its OWN outcome, never `failed`: no exit status was
    // ever observed, so we neither claim one nor invent an explanation for it.
    // (It used to arrive only from sweep_boot(), where "interrupted by a
    // backend restart" was roughly true; the pid-confirmed-death sweeper made
    // it the routine outcome of a process that simply went away.) The
    // registry's own error text, if it has one, is left exactly as it is.
    else if (rec.state === 'interrupted') {
      j.status = 'interrupted';
      j.detail = rec.detail || j.detail;
    }
    else j.status = rec.state === 'done' ? 'done' : rec.state === 'failed' ? 'failed' : 'running';
    out.push(j);
  }
  return out;
}

// Re-render on SPA navigation so "mine" highlighting tracks the open thread.
function watchThread() {
  let last = currentThread();
  pollTimer = setInterval(() => {
    const c = currentThread();
    if (c !== last) { last = c; if (jobs.length) render(); }
  }, 800);
}

export function initJobs() {
  if (els) return;                 // idempotent
  ensureDom();
  subscribeTasks((records) => { jobs = overlayJobs(records); render(); });
  watchThread();
}

// Self-boot on import (app.js just needs to import this module once).
if (typeof window !== 'undefined' && typeof document !== 'undefined') {
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initJobs, { once: true });
  } else {
    initJobs();
  }
}

// Mobile shell: assembles the active surface + bottom tab bar + sheets, owns
// the mobile action handlers, and wires real touch gestures (swipe-to-archive,
// pull-to-refresh). Reuses desktop surface renderers for the long-tail screens
// behind "More" (research/library/notes/settings) via a single-column wrapper.

import { icon } from '../icons.js';
import { renderCenter } from '../surfaces.js';
import { renderTabBar, mChat, mInbox, mEmailList, mEmailReader, mCalendar, mMore, mToastHtml, mPtr } from './mobile-surfaces.js';
import { renderCompanionSheet, renderCaptureSheet, renderComposeSheet, renderConvDrawer, renderModelSheet, renderSnoozeSheet } from './mobile-sheets.js';
import { convActionSheet } from './mobile-conv-sheet.js';
import { runtime } from '../live/runtime.js';
import { apiJson } from '../live/api.js';
import { recordCapture, readRecentCaptures } from './mobile-data.js';
import { cardActions, isInvite, swipeIntent } from '../live/inbox-logic.js';
import { edgeSwipeBlocked } from './mobile-history.js';
import { armSwallow, shouldSwallowClick, scheduleSwallowDisarm } from './longpress.js';
import { startClosingSheet, closeAnimMs } from './sheet-close.js';

// Shared timed second half of an animated sheet close: startClosingSheet has
// already flipped the closing flag (still rendered, exit class applied); once
// the animation has had time to play, flip the open flag false and clear the
// closing flag, then re-render to actually drop the sheet's markup. Reading
// `runtime.render` at call time (not destructured above) since runtime.render
// is only ever swapped once, at boot (app.js), but this keeps the helper
// agnostic either way.
//
// Race guard (found in review): this setTimeout is NOT cancelled if the sheet
// is reopened before it fires — the corresponding open action (openCompanion/
// openCapture/openModelSheet, below) clears `closingFlag` back to false the
// moment it reopens, so this stale callback's `if (!state[closingFlag])
// return;` check no-ops instead of force-closing whatever opened in the
// meantime. The same check also collapses N redundant timers from a rapid
// multi-tap close on the SAME sheet down to one real effect: the first timer
// to fire clears closingFlag, so every later stale timer for that same close
// sees it already false and returns immediately.
function closeSheetAnimated(state, openFlag, closingFlag) {
  startClosingSheet(state, openFlag, closingFlag);
  const reduced = typeof matchMedia === 'function' && matchMedia('(prefers-reduced-motion: reduce)').matches;
  setTimeout(() => {
    if (!state[closingFlag]) return; // reopened (or already closed) since this timer was scheduled
    state[openFlag] = false;
    state[closingFlag] = false;
    runtime.render();
  }, closeAnimMs(reduced));
}

const PUSHED_SURFACES = new Set(['approvals', 'research', 'library', 'notes', 'settings']);

// Task 3.4: pure direction→class mapping for the inbox swipe-card background
// hint (mobile.css .m-swipe.dir-right/.dir-left, applied to the card's wrap
// element while dragging — see wireMobileGestures below). Right-swipe reveals
// the left-aligned primary-action hint; left-swipe reveals the right-aligned
// dismiss hint. Pulled out as its own function so the direction logic is
// testable without a pointer-event/DOM environment.
export function swipeDirClass(dx) {
  if (dx > 0) return 'dir-right';
  if (dx < 0) return 'dir-left';
  return null;
}

// Task 6.1: pull-to-refresh on the pushed More surfaces (notes/library/
// research/settings). `.m-pushed` (mobile.css: flex:1;overflow:auto) IS the
// scroll container for whatever desktop renderer renderCenter produces here,
// so it's the right element for data-ptr — wireMobileGestures' touchstart
// handler resolves the pullable feed via `closest('[data-ptr]')` and its
// release calls the generic refresh() (doRefresh in app.js), which re-derives
// the active surface from state.mSub — already correctly pointed at `sub`
// here — so no per-surface plumbing is needed beyond the attribute + the
// indicator markup itself (mPtr, shared with mobile-surfaces.js's own
// data-ptr feeds).
function pushedSurface(s, sub) {
  const back = icon('<path d="m15 18-6-6 6-6"/>', { size: 20, sw: 2.2 });
  return `
  <div class="m-head" style="display:flex;align-items:center;gap:6px;padding-top:calc(env(safe-area-inset-top,0px) + 14px);padding-bottom:10px">
    <button class="m-back" data-act="mBackToHub">${back}<span>More</span></button>
  </div>
  <div class="m-pushed" data-ptr="1">${mPtr(s)}${renderCenter({ ...s, surface: sub })}</div>
  ${mToastHtml(s)}`;
}

export function renderMobile(s) {
  const reader = s.mTab === 'email' && s.mReader;
  const composing = s.mTab === 'chat' && s.keyboard;
  // The tab bar is always rendered (except in the email reader) and hidden via
  // the `.kb-up` class while composing — so toggling the keyboard never rebuilds
  // the composer DOM (see setMobileKb in app.js).
  const showTabBar = !reader;

  let body;
  if (reader) body = mEmailReader(s);
  else if (s.mTab === 'chat') body = mChat(s);
  else if (s.mTab === 'inbox') body = mInbox(s);
  else if (s.mTab === 'email') body = mEmailList(s);
  else { // more
    if (s.mSub === 'calendar') body = mCalendar(s);
    else if (s.mSub && PUSHED_SURFACES.has(s.mSub)) body = pushedSurface(s, s.mSub);
    else body = mMore(s);
  }

  const sheets =
    (s.companionSheetOpen ? renderCompanionSheet(s) : '') +
    (s.quickCaptureOpen ? renderCaptureSheet(s) : '') +
    (s.composeOpen ? renderComposeSheet(s) : '') +
    (s.mModelSheetOpen ? renderModelSheet(s) : '') +
    // Self-guarded (renders '' with no s.inboxSnoozeFor) — see mobile-sheets.js.
    renderSnoozeSheet(s) +
    // Self-guarded too: '' unless a drawer row's "⋯" / long-press set an id.
    // It renders before the drawer markup in source order, but its z-index
    // (mobile.css .m-conv-sheet, the message-sheet layer) puts it on top of
    // the drawer it was opened from, which stays visible underneath.
    convActionSheet(s);

  // The conversation drawer is ALWAYS in the DOM (off-screen when closed) so the
  // edge-swipe gesture can finger-track it without rebuilding innerHTML mid-touch.
  return `<div class="m-app${composing ? ' kb-up' : ''}">${body}${showTabBar ? renderTabBar(s) : ''}${sheets}${renderConvDrawer(s)}</div>`;
}

// ---- mobile action handlers (merged into the shared action map) -----------
export function mobileActions(state) {
  // Clears EVERY overlay flag — including the email compose sheet, the inbox
  // reader, and the long-press message sheet, which used to survive a tab
  // switch and re-open on return.
  const closeSheets = () => {
    state.companionSheetOpen = false; state.quickCaptureOpen = false;
    state.mModelSheetOpen = false; state.mDrawerOpen = false;
    state.composeOpen = false; state.inboxReader = null;
    // The inbox snooze sheet (⏰ tap / left-swipe) is otherwise untouched by a
    // tab switch — it lives on state.inboxSnoozeFor, set by the shared
    // live/inbox.js `snooze` action, which has no idea a mobile tab exists.
    // Without clearing it here, switching off the Inbox tab left it truthy,
    // and renderSnoozeSheet (self-guarded only on that flag) would pop back
    // open over whatever surface came next.
    state.inboxSnoozeFor = null;
    // Clear every animated-close "closing" flag alongside the bulk instant
    // clear above — this is a hard teardown (tab switch), not a graceful
    // close, so it shouldn't leave a *Closing flag dangling that a later
    // re-open (on whichever surface comes next) would have to fight.
    state.companionSheetClosing = false; state.quickCaptureClosing = false;
    state.mModelSheetClosing = false; state.composeClosing = false;
    state.inboxSnoozeClosing = false;
    if (state.live && state.live.chat) state.live.chat.mobileSheetMsgId = null;
  };
  return {
    mGo: (tab) => { state.mTab = tab; state.mSub = null; state.mReader = false; state.keyboard = false; closeSheets(); },
    // Center "+" tap → start a fresh thread on the Chat tab (the expected mental
    // model for a centered "+"). Long-press routes to openCapture instead — see
    // wireMobileGestures. Capture is the secondary branch, not a co-equal button.
    mNewChat: () => {
      state.mTab = 'chat'; state.mSub = null; state.mReader = false; state.keyboard = false; closeSheets();
      if (runtime.actions && runtime.actions.newChat) runtime.actions.newChat();
    },
    mOpenSub: (id) => {
      state.mTab = 'more';
      if (id === 'scheduled') {
        // Open the shared cron command-center modal directly (cron.js). Fall
        // back to the Settings section if that script hasn't loaded.
        if (typeof window.openCronModal === 'function') { window.openCronModal(); return; }
        state.mSub = 'settings'; state.setSection = 'scheduled';
      } else state.mSub = id;
    },
    mBackToHub: () => { state.mSub = null; },
    mOpenReader: (i) => { state.selEmail = Number(i); state.mReader = true; state.mEmailOpened = true; },
    mCloseReader: () => { state.mReader = false; },
    // Reopening clears the *Closing flag (race guard, see closeSheetAnimated
    // above) — otherwise a tap that reopens a sheet while its previous close
    // is still mid-animation would (a) render it wrongly stamped `.closing`
    // and (b) get force-closed 200ms later by the stale timer from the CLOSE
    // that already happened.
    openCompanion: () => { state.companionSheetOpen = true; state.companionSheetClosing = false; },
    closeCompanion: () => { closeSheetAnimated(state, 'companionSheetOpen', 'companionSheetClosing'); },
    companionTab: (t) => { state.companionTab = t; },
    openCapture: () => {
      state.quickCaptureOpen = true;
      state.quickCaptureClosing = false;
      state.captureType = state.captureType || 'remind';
      // Real recents (task 3.6) — re-read on every open so a capture written
      // from elsewhere (or a prior session) is picked up.
      try { state.captureRecents = readRecentCaptures(localStorage); } catch (_) { state.captureRecents = []; }
    },
    closeCapture: () => { closeSheetAnimated(state, 'quickCaptureOpen', 'quickCaptureClosing'); },
    // Opening the conversations list is exactly when you're looking for a thread
    // you just started — pull a fresh list so a newly-created (or out-of-band)
    // thread is always there, regardless of send-timing. Fire-and-forget: the
    // drawer opens instantly and re-renders when the list lands.
    openConvSheet: () => {
      closeSheets();
      state.mDrawerOpen = true;
      // Land on the active thread's project (spec 3, mobile): the group model
      // already expands it; scroll its header into view after the render.
      const pid = runtime.state && runtime.state.live && runtime.state.live.chat && runtime.state.live.chat.folder;
      if (pid && typeof requestAnimationFrame === 'function') {
        requestAnimationFrame(() => {
          const el = document.querySelector(`[data-conv-drawer] [data-proj-anchor="${pid}"]`);
          if (el && el.scrollIntoView) el.scrollIntoView({ block: 'start' });
        });
      }
      if (runtime.actions && runtime.actions.reloadSessions) runtime.actions.reloadSessions();
    },
    // Edge-swipe conversation drawer (the finger-tracked open/close lives in
    // wireMobileGestures; these handle the tap affordances / scrim dismiss).
    openConvDrawer: (side) => {
      closeSheets();
      state.mDrawerSide = (side === 'right' ? 'right' : 'left');
      state.mDrawerOpen = true;
      // Land on the active thread's project (spec 3, mobile): the group model
      // already expands it; scroll its header into view after the render.
      const pid = runtime.state && runtime.state.live && runtime.state.live.chat && runtime.state.live.chat.folder;
      if (pid && typeof requestAnimationFrame === 'function') {
        requestAnimationFrame(() => {
          const el = document.querySelector(`[data-conv-drawer] [data-proj-anchor="${pid}"]`);
          if (el && el.scrollIntoView) el.scrollIntoView({ block: 'start' });
        });
      }
      if (runtime.actions && runtime.actions.reloadSessions) runtime.actions.reloadSessions();
    },
    closeDrawer: () => { state.mDrawerOpen = false; },
    // Thread-actions sheet (drawer row "⋯" / long-press). The drawer stays
    // open underneath: dismissing the sheet returns you to the list you were
    // looking at, and Back peels them off one at a time (mobile-history.js).
    openConvActions: (id) => {
      if (!id || !state.live || !state.live.chat) return;
      state.live.chat.mobileConvSheetId = id;
    },
    closeConvActions: () => {
      if (!state.live || !state.live.chat) return;
      state.live.chat.mobileConvSheetId = null;
    },
    mSelectSession: (id) => { state.mDrawerOpen = false; if (runtime.actions && runtime.actions.selectSession) runtime.actions.selectSession(id); },
    openModelSheet: async () => {
      closeSheets();
      state.mModelSheetOpen = true;
      state.mModelSheetClosing = false;
      if (runtime.actions && runtime.actions.loadModelOptions) await runtime.actions.loadModelOptions();
    },
    closeModelSheet: () => { closeSheetAnimated(state, 'mModelSheetOpen', 'mModelSheetClosing'); },
    mSetModel: (id) => { state.mModelSheetOpen = false; if (runtime.actions && runtime.actions.setModel) runtime.actions.setModel(id); },
    mTogglePinModel: (id) => { if (runtime.actions && runtime.actions.togglePinModel) runtime.actions.togglePinModel(id); },
    mSetDefaultModel: (id) => { if (runtime.actions && runtime.actions.setDefaultModel) runtime.actions.setDefaultModel(id); },
    setCaptureType: (t) => { state.captureType = t; },
    // Quick-capture submit: persist the draft as a note (kind = remind/note/task),
    // optimistically close, restore on failure so the capture is never lost.
    sendCapture: async () => {
      const text = (state.captureDraft || '').trim();
      if (!text) { state.quickCaptureOpen = false; return; }
      const kind = state.captureType || 'remind';
      const title = text.split('\n')[0].slice(0, 80);
      state.quickCaptureOpen = false;
      state.captureDraft = '';
      try { runtime.render(); } catch (_) {}
      try {
        await apiJson('/api/notes', { title, content: text, kind });
        // Task 3.6: record the REAL capture (not a mock row) for the "recent
        // captures" list, only on confirmed success.
        try { state.captureRecents = recordCapture(localStorage, { text, type: kind, ts: Date.now() }); } catch (_) {}
      } catch (_) {
        // restore so the user doesn't lose what they typed
        state.captureDraft = text;
        state.quickCaptureOpen = true;
        state.quickCaptureClosing = false; // race guard, see openCapture
        try { runtime.render(); } catch (_) {}
      }
    },
  };
}

// ---- touch gestures -------------------------------------------------------
// Direct-DOM during drag (no re-render thrash); commit on release.
export function wireMobileGestures({ root, state, commitArchive, refresh, render, onOverlayChange }) {
  // Swipe thresholds: right >+84 = primary, left <-84 = dismiss, left <-140 = snooze.
  // SWIPE_COMMIT retained as the minimum magnitude that triggers any action.
  const SWIPE_COMMIT = -84;   // (left) minimum commit threshold — any left intent
  const SWIPE_MAX = -160;     // max visual travel on left; right travel capped below

  // --- horizontal swipe-to-archive (pointer events) ------------------------
  // touch-action:pan-y lets the browser own vertical scroll, so HORIZONTAL
  // drags are ours to preventDefault — pointer events work cleanly here.
  let drag = null; // { mode:'swipe'|'pending', card, id, startX, startY }

  root.addEventListener('pointerdown', (e) => {
    if (e.pointerType === 'mouse' && e.button !== 0) return;
    // iOS standalone PWA: arming a non-passive pointer chain on a tap that
    // lands on an interactive element (button/anchor/[data-act]) suppresses
    // the synthetic click on release — swipe worked but the buttons on inbox
    // cards silently no-op'd. Skip the gesture for those hits so the browser
    // dispatches a normal click through redesign/app.js's delegated handler.
    if (e.target.closest('button, a, input, select, textarea, label, [data-act]')) return;
    const card = e.target.closest('[data-swipe-card]');
    if (card) drag = { mode: 'pending', card, id: card.getAttribute('data-swipe-card'), startX: e.clientX, startY: e.clientY };
  });

  root.addEventListener('pointermove', (e) => {
    if (!drag) return;
    const dx = e.clientX - drag.startX;
    const dy = e.clientY - drag.startY;
    if (drag.mode === 'pending') {
      if (Math.abs(dx) > Math.abs(dy) * 1.5 && Math.abs(dx) > 10) { drag.mode = 'swipe'; drag.card.classList.add('swiping'); drag.card.classList.remove('snap'); }
      else if (Math.abs(dy) > 8) drag = null; // vertical → let the pull/scroll handlers have it
      return;
    }
    if (drag.mode === 'swipe') {
      // Allow both directions: left up to SWIPE_MAX, right up to +100px visual travel.
      const t = Math.max(SWIPE_MAX, Math.min(100, dx));
      drag.card.style.transform = `translateX(${t}px)`;
      drag.dx = t;
      // Direction class lives on the WRAP (.m-swipe — the common ancestor of
      // .m-swipe-bg and .m-swipe-card, see mInbox), not the card itself:
      // .m-swipe-bg is a sibling of the card, so mobile.css's
      // .m-swipe.dir-right/.dir-left rules need it on the shared parent to
      // reach the hint layer underneath.
      const wrap = drag.card.parentElement;
      if (wrap) {
        const dir = swipeDirClass(t);
        wrap.classList.toggle('dir-right', dir === 'dir-right');
        wrap.classList.toggle('dir-left', dir === 'dir-left');
      }
      e.preventDefault();
    }
  }, { passive: false });

  const endSwipe = () => {
    if (!drag) return;
    const d = drag; drag = null;
    if (d.mode !== 'swipe') return;
    const cardWidth = d.card.offsetWidth || 360;
    const intent = swipeIntent(d.dx, cardWidth);
    if (intent) {
      const id = String(d.id);
      // Committed swipe: this card is about to be removed/replaced by render() —
      // clear its in-flight drag transform immediately rather than leaving the
      // partial translateX() frozen for the instant before the rebuild, which
      // read as a stutter. No transition plays here (nothing to ease into; the
      // card's gone next paint) — that's the intended fix per the design doc,
      // not a bug to coordinate around.
      d.card.style.transition = 'none';
      d.card.style.transform = 'translateX(0)';
      if (intent === 'primary') {
        // Find the primary action for this item and call it.
        const items = state.live && state.live.inbox && state.live.inbox.items;
        const item = Array.isArray(items) ? items.find((m) => String(m.id) === id) : null;
        // Calendar invites: never auto-RSVP on a swipe — sending "Yes" emails
        // the organizer, far too easy to fire by accident. Require a button tap.
        if (item && isInvite(item)) {
          // Not actually a commit — snap back like an abandoned swipe, so undo
          // the transition:none set above and let .snap ease back to rest.
          d.card.classList.remove('swiping');
          d.card.classList.add('snap');
          d.card.style.transition = '';
          d.card.style.transform = 'translateX(0)';
          render();
          return;
        }
        const actions = item ? cardActions(item) : [];
        const primary = actions.find((a) => a.role === 'primary');
        if (primary && runtime.actions && runtime.actions[primary.action]) {
          runtime.actions[primary.action](id);
        } else {
          // No primary action — fall back to dismiss.
          if (runtime.actions && runtime.actions.dismiss) runtime.actions.dismiss(id);
          else commitArchive(id);
        }
      } else if (intent === 'snooze') {
        // Open the snooze menu (simpler/safer than committing a preset directly).
        if (runtime.actions && runtime.actions.snooze) runtime.actions.snooze(id);
      } else if (intent === 'dismiss') {
        if (runtime.actions && runtime.actions.dismiss) runtime.actions.dismiss(id);
        else commitArchive(id);
      }
      render();
    } else {
      // Below commit threshold — snap back. No render() on this path (unlike
      // every branch above), so the dir-right/dir-left class set during the
      // drag won't be cleared by a DOM rebuild — remove it here or the hint
      // layer stays tinted under the resting card until the next swipe.
      d.card.classList.remove('swiping');
      d.card.classList.add('snap');
      d.card.style.transform = 'translateX(0)';
      const wrap = d.card.parentElement;
      if (wrap) wrap.classList.remove('dir-right', 'dir-left');
    }
  };
  root.addEventListener('pointerup', endSwipe);
  root.addEventListener('pointercancel', endSwipe);

  // --- pull-to-refresh (touch events) --------------------------------------
  // Pointer events lose this fight: under touch-action:pan-y iOS treats a
  // vertical drag as a scroll and fires pointercancel before we can classify
  // it, so the pull never starts. A non-passive touchmove with preventDefault
  // DOES win over native scroll — that's the reliable way to build PTR. We only
  // preventDefault while at the very top and pulling DOWN, so normal scrolling
  // (and horizontal swipe) are untouched.
  const PULL_TRIGGER = 60;    // px of indicator height that fires refresh
  const PULL_MAX = 90;
  const RESIST = 0.55;        // finger travel → indicator height (rubber-band feel)
  let ptr = null; // { feed, el, startX, startY, active, h }

  const ARM = 24; // px of deliberate downward travel before a pull is even armed

  root.addEventListener('touchstart', (e) => {
    if (e.touches.length !== 1 || state.refreshing) { ptr = null; return; } // never stack a pull on an in-flight refresh
    let feed = e.target.closest('[data-ptr]');
    let fromChrome = false;
    if (!feed) {
      // Classic parity: the top chrome (header / pull handle) isn't a scroll
      // ancestor of the message list, so a downward pull there must refresh
      // regardless of how far the thread is scrolled. Anchor to the screen's
      // own feed (chrome + feed are siblings inside .m-app).
      const chrome = e.target.closest('.m-head, .m-comp-handle');
      if (chrome) { feed = chrome.parentElement.querySelector('[data-ptr]'); fromChrome = true; }
    }
    if (!feed || (!fromChrome && feed.scrollTop > 0)) { ptr = null; return; }
    const t = e.touches[0];
    ptr = { feed, el: feed.querySelector('.m-ptr'), startX: t.clientX, startY: t.clientY, active: false, h: 0, fromChrome };
  }, { passive: true });

  root.addEventListener('touchmove', (e) => {
    if (!ptr) return;
    const t = e.touches[0];
    const dx = t.clientX - ptr.startX;
    const dy = t.clientY - ptr.startY;
    // bail (let native scroll / sideways swipe win) if not yet committed to a pull.
    // A chrome-anchored pull ignores the feed's scroll position (the header isn't
    // its scroll ancestor), matching classic.
    const scrolled = !ptr.fromChrome && ptr.feed.scrollTop > 0;
    if (!ptr.active && (scrolled || dy < ARM || Math.abs(dx) > dy)) {
      if (dy < 0 || scrolled || Math.abs(dx) > dy) ptr = null; // clearly not a pull — release it
      return; // otherwise keep waiting for a deliberate downward pull
    }
    ptr.active = true;
    ptr.h = Math.max(0, Math.min((dy - ARM) * RESIST, PULL_MAX));
    if (ptr.el) ptr.el.style.height = ptr.h + 'px';
    e.preventDefault(); // beat native scroll/rubber-band — only once a real pull is armed
  }, { passive: false });

  const endPull = () => {
    if (!ptr) return;
    const p = ptr; ptr = null;
    if (p.active && p.h >= PULL_TRIGGER) refresh();
    else if (p.el) p.el.style.height = '0px';
  };
  root.addEventListener('touchend', endPull);
  root.addEventListener('touchcancel', endPull);

  // --- pull-up from bottom → rubber-band → refresh -------------------------
  // Mirror of the top PTR, anchored to the END of a bottom-pinned feed (chat).
  // Arms when the finger starts on a [data-ptr-btm] feed pinned at the bottom
  // and drags UP; grows .m-ptr-btm height while re-pinning scrollTop to the
  // bottom so the newest message lifts and the indicator reveals underneath.
  // Release past PULL_TRIGGER → refresh(). Non-passive touchmove wins against
  // native rubber-band scroll once a real pull is armed.
  let pup = null; // { feed, el, startX, startY, active, h }
  const atBottom = (feed) => (feed.scrollHeight - feed.clientHeight - feed.scrollTop) <= 2;

  root.addEventListener('touchstart', (e) => {
    if (e.touches.length !== 1 || state.refreshing) { pup = null; return; }
    if (state.quickCaptureOpen || state.companionSheetOpen) { pup = null; return; }
    const feed = e.target.closest('[data-ptr-btm]');
    if (!feed || !atBottom(feed)) { pup = null; return; }
    const t = e.touches[0];
    pup = { feed, el: feed.querySelector('.m-ptr-btm'), startX: t.clientX, startY: t.clientY, active: false, h: 0 };
  }, { passive: true });

  root.addEventListener('touchmove', (e) => {
    if (!pup) return;
    const t = e.touches[0];
    const dx = t.clientX - pup.startX;
    const dy = pup.startY - t.clientY; // positive = upward drag
    // Wait for a deliberate upward pull before we commit. Downward drags,
    // horizontal swipes, or scroll-away-from-bottom releases the arm.
    if (!pup.active) {
      const scrolledAway = !atBottom(pup.feed);
      if (scrolledAway || dy < ARM || Math.abs(dx) > dy) {
        if (dy < 0 || scrolledAway || Math.abs(dx) > dy) pup = null;
        return;
      }
      pup.active = true;
    }
    pup.h = Math.max(0, Math.min((dy - ARM) * RESIST, PULL_MAX));
    if (pup.el) {
      pup.el.style.height = pup.h + 'px';
      pup.el.classList.toggle('open', pup.h > 0);
      pup.el.classList.toggle('ptr-ready', pup.h >= PULL_TRIGGER);
    }
    // Re-pin feed to the bottom so the growing indicator lifts content up
    // instead of extending below the viewport.
    pup.feed.scrollTop = pup.feed.scrollHeight;
    e.preventDefault();
  }, { passive: false });

  const endPullUp = () => {
    if (!pup) return;
    const p = pup; pup = null;
    if (p.active && p.h >= PULL_TRIGGER) {
      try { if (navigator.vibrate) navigator.vibrate(6); } catch (_) { /* no haptics */ }
      refresh();
    } else if (p.el) {
      p.el.style.height = '0px';
      p.el.classList.remove('open', 'ptr-ready');
    }
  };
  root.addEventListener('touchend', endPullUp);
  root.addEventListener('touchcancel', endPullUp);

  // --- long-press the center "+" → quick capture ---------------------------
  // Tap fires mNewChat (new thread); holding ~450ms opens the capture sheet
  // instead, and we swallow the click that follows so a new thread isn't ALSO
  // created. Movement past a small threshold cancels (it was a scroll/swipe).
  //
  // The swallow gate (armSwallow/shouldSwallowClick/scheduleSwallowDisarm,
  // longpress.js) stays armed until the ACTUAL pointerup rather than a fixed
  // timer — holding past the old 700ms window let the release click through
  // unguarded, which fired mNewChat right under the just-opened sheet
  // (closeSheets() closed it again and started a fresh thread).
  const LP_MS = 450;
  let lp = null; // { sx, sy, timer }
  const swallowGate = {};
  const swallowIo = { setTimer: (fn, ms) => setTimeout(fn, ms), clearTimer: (t) => clearTimeout(t) };
  const clearLp = () => { if (lp) { clearTimeout(lp.timer); lp = null; } };
  const fireCaptureLongPress = () => {
    lp = null;
    state.quickCaptureOpen = true;
    state.quickCaptureClosing = false; // race guard, see openCapture
    state.captureType = state.captureType || 'remind';
    try { if (navigator.vibrate) navigator.vibrate(8); } catch (_) { /* no haptics */ }
    armSwallow(swallowGate);
    render();
  };
  root.addEventListener('click', (e) => {
    if (!shouldSwallowClick(swallowGate)) return;
    e.stopPropagation();
    e.preventDefault();
  }, true);
  root.addEventListener('pointerdown', (e) => {
    const btn = e.target.closest('.m-add-btn');
    if (!btn) return;
    lp = { sx: e.clientX, sy: e.clientY, timer: setTimeout(fireCaptureLongPress, LP_MS) };
  });
  root.addEventListener('pointermove', (e) => {
    if (lp && (Math.abs(e.clientX - lp.sx) > 8 || Math.abs(e.clientY - lp.sy) > 8)) clearLp();
  });
  const endLp = () => { clearLp(); scheduleSwallowDisarm(swallowGate, swallowIo); };
  root.addEventListener('pointerup', endLp);
  root.addEventListener('pointercancel', endLp);

  // --- tap header background → scroll current surface to top --------------
  // Twitter/Slack convention: iOS's status-bar-tap doesn't reach nested
  // scrollers in a PWA, so we give the header itself the affordance. Ignores
  // taps that land on real controls (buttons/anchors/[data-act]) so the model
  // chip, conversation switch, back button etc. keep working.
  root.addEventListener('click', (e) => {
    const head = e.target.closest('.m-head');
    if (!head) return;
    if (e.target.closest('button, a, input, select, textarea, label, [data-act]')) return;
    const scroller = head.parentElement && head.parentElement.querySelector('.m-scroll');
    if (!scroller) return;
    try { scroller.scrollTo({ top: 0, behavior: 'smooth' }); }
    catch (_) { scroller.scrollTop = 0; }
  });

  // --- edge-swipe → conversation drawer ------------------------------------
  // Swipe inward from the very left OR right screen edge to pull out the thread
  // list; swipe it back toward its edge (or tap the scrim) to dismiss. The drawer
  // markup is always in the DOM (renderConvDrawer), so we finger-track it by
  // mutating transform directly — no innerHTML rebuild mid-gesture.
  const EDGE = 26;              // px from a screen edge that arms an open-swipe
  const DRAWER_W = () => Math.min(340, Math.round(window.innerWidth * 0.86));
  const OPEN_AT = 0.32;         // fraction of drawer width that commits open/stays-open
  const FLICK_V = 0.45;         // px/ms toward-open at release that commits regardless of distance
  let edg = null;              // { side, startX, startY, active, closing, shown, lastX, lastT, vx }

  const drawerEl = () => root.querySelector('[data-conv-drawer]');
  const scrimEl = () => root.querySelector('.m-drawer-scrim');

  const primeDrawer = (side) => {
    const el = drawerEl(); const sc = scrimEl();
    if (el) { el.classList.remove('left', 'right'); el.classList.add(side, 'dragging'); }
    if (sc) sc.classList.add('dragging');
  };
  const applyDrawer = (side, shown, w) => {
    const el = drawerEl(); const sc = scrimEl();
    if (el) {
      const off = side === 'left' ? shown - w : w - shown; // shown=0 → fully hidden
      el.style.transform = `translateX(${off}px)`;
    }
    if (sc) { sc.style.opacity = String(Math.max(0, Math.min(1, shown / w))); sc.style.pointerEvents = shown > 4 ? 'auto' : 'none'; }
  };
  // Mirror renderConvDrawer's open/closed a11y attributes onto the LIVE node.
  // The swipe path commits open/close right here without a render() — calling
  // render() would rebuild root.innerHTML mid-settle and snap the drawer to
  // its endpoint instead of letting the .24s transform transition finish
  // (the whole reason this drawer is finger-tracked on a persistent node).
  // Without this sync, a swipe-OPENED drawer kept the stale `inert` +
  // aria-hidden="true" + tabindex="-1" from its last closed render (dead to
  // keyboard/SR/touch until reloadSessions' async render landed), and a
  // swipe-CLOSED drawer stayed Tab-reachable. Must match renderConvDrawer's
  // output exactly so the next real render is a no-op visually.
  const syncDrawerA11y = (el, open) => {
    if (!el) return;
    if (open) el.removeAttribute('inert'); else el.setAttribute('inert', '');
    el.setAttribute('aria-hidden', String(!open));
    el.setAttribute('aria-modal', String(open));
    el.querySelectorAll('[data-act="mSelectSession"]').forEach((r) => r.setAttribute('tabindex', open ? '0' : '-1'));
  };
  const finishDrawer = (side, open) => {
    const el = drawerEl(); const sc = scrimEl();
    state.mDrawerSide = side;
    state.mDrawerOpen = open;
    if (el) { el.classList.remove('dragging'); el.style.transform = ''; el.classList.toggle('open', open); syncDrawerA11y(el, open); }
    if (sc) { sc.classList.remove('dragging'); sc.style.opacity = ''; sc.style.pointerEvents = ''; sc.classList.toggle('open', open); }
    // Swipe-open commits here too (bypasses openConvDrawer) — refresh on open so
    // a just-started thread is always in the list.
    if (open && runtime.actions && runtime.actions.reloadSessions) runtime.actions.reloadSessions();
    // No render() on this path (see comment above) — sync Back-button history here.
    if (onOverlayChange) onOverlayChange();
  };

  root.addEventListener('touchstart', (e) => {
    if (e.touches.length !== 1) { edg = null; return; }
    const t = e.touches[0];
    if (state.mDrawerOpen) {
      // Drawer is open — arm a drag-to-close only if the touch lands on the panel.
      if (t.target && t.target.closest && t.target.closest('[data-conv-drawer]')) {
        edg = { side: state.mDrawerSide === 'right' ? 'right' : 'left', startX: t.clientX, startY: t.clientY, active: false, closing: true, shown: DRAWER_W() };
      } else { edg = null; }
      return;
    }
    // Block opening while another surface owns the gesture layer — including
    // the compose sheet, the inbox/email reader, and the message-tools sheet,
    // which used to be missing here: the drawer could open right OVER any of
    // them, and one hardware Back then closed everything at once (see
    // mobile-history.js's closeTopmost). edgeSwipeBlocked is the single
    // source of truth shared with the Back-stack layer model.
    if (edgeSwipeBlocked(state)) { edg = null; return; }
    const x = t.clientX;
    if (x <= EDGE) edg = { side: 'left', startX: x, startY: t.clientY, active: false, closing: false, shown: 0 };
    else if (x >= window.innerWidth - EDGE) edg = { side: 'right', startX: x, startY: t.clientY, active: false, closing: false, shown: 0 };
    else edg = null;
  }, { passive: true });

  root.addEventListener('touchmove', (e) => {
    if (!edg) return;
    const t = e.touches[0];
    const dx = t.clientX - edg.startX;
    const dy = t.clientY - edg.startY;
    const w = DRAWER_W();
    if (!edg.active) {
      if (Math.abs(dy) > Math.abs(dx) && Math.abs(dy) > 8) { edg = null; return; } // vertical → let scroll win
      // Opening drags inward; closing drags back toward the drawer's own edge.
      const progress = edg.closing
        ? (edg.side === 'left' ? -dx : dx)
        : (edg.side === 'left' ? dx : -dx);
      if (progress > 10) { edg.active = true; edg.lastX = t.clientX; edg.lastT = performance.now(); edg.vx = 0; primeDrawer(edg.side); }
      else if (Math.abs(dx) > 10) { edg = null; return; } // wrong direction
      else return;
    }
    // Track toward-open velocity (px/ms) for a flick-to-open on release.
    const now = performance.now();
    const dt = now - (edg.lastT || now);
    if (dt > 0) {
      const stepToward = edg.side === 'left' ? (t.clientX - edg.lastX) : (edg.lastX - t.clientX);
      edg.vx = stepToward / dt;
      edg.lastX = t.clientX; edg.lastT = now;
    }
    const base = edg.closing ? w : 0;
    let shown = edg.side === 'left' ? base + dx : base - dx;
    shown = Math.max(0, Math.min(w, shown));
    edg.shown = shown;
    applyDrawer(edg.side, shown, w);
    e.preventDefault(); // beat native scroll / iOS edge-back once a real drag is armed
  }, { passive: false });

  const endEdge = () => {
    if (!edg) return;
    const ed = edg; edg = null;
    if (!ed.active) return;
    const w = DRAWER_W();
    // Commit open on either enough travel OR a decisive inward flick.
    const open = ed.shown >= w * OPEN_AT || (ed.vx || 0) >= FLICK_V;
    finishDrawer(ed.side, open);
  };
  root.addEventListener('touchend', endEdge);
  root.addEventListener('touchcancel', endEdge);
}

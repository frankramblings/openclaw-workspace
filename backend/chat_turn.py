"""Chat-turn engine for /api/chat_stream.

Extracted from app.py (Task 19). The route in app.py stays a thin binding
(parse request → resolve attachments → start the detached recorder → tail
event_store). This module owns everything about ONE turn:

  - model/speed/title helpers (auto-title a fresh thread, map speed→thinking)
  - the SSE frame utilities (_is_done_frame / _sse_frame / reply_after)
  - per-turn timing telemetry (_turn_timing_record / _log_turn_timing)
  - the late-reply salvage poll (_late_reply)
  - the detached recorder (record_turn / start_turn_recorder) — the single
    writer that drains a turn's frames into event_store, independent of any
    reader
  - drive_turn: the turn's source of truth (web search → gateway relay → late
    reply → metrics → draft doc_update → DONE)
  - post_tail: the POST reader's replay-then-live-tail of event_store
  - busy_stream: the "a turn is already running" short-circuit

The `_ACTIVE_RUNS` / `_TURN_TASKS` registries live in app.py (the lifespan
reaper and the resume/stop routes share them); they are passed in explicitly
(`active_runs`, `turn_tasks`) rather than importing app back — this module must
never import app (circular). App-level hooks that tests monkeypatch on the app
module (`maybe_auto_extract`, `_spawn`, `_log_turn_timing`) are likewise passed
into drive_turn by the route so the patches keep taking effect.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time

from . import (bridge, changes, config, draft_mode, event_store, gateway_label, local_llm,
               project_classify, promise_guard, push, sessions_store,
               terminals, turn_state, websearch)
from .attachments import _terminal_attachments

# Log under "backend.app" (not __name__): these turn-engine warnings were emitted
# by app.py before Task 19's mechanical extraction, and keeping the record's
# logger name identical is part of "no behavior change" — log filters and the
# observability test that pins turn-close warnings to backend.app stay valid.
_log = logging.getLogger("backend.app")


CHANGES_TIMEOUT_S = 5.0
_CHANGES_TASKS: set = set()


async def changes_begin(session_key: str, turn_id: int) -> None:
    """Open the change-review window for this turn. Bounded and never raises:
    a slow or failing scan must not delay or break the turn.

    The deadline is passed through because wait_for cannot stop the worker
    thread: without it a scan that finishes after we gave up would register an
    _ACTIVE entry for a turn that has already ended."""
    try:
        deadline = time.monotonic() + CHANGES_TIMEOUT_S
        await asyncio.wait_for(asyncio.to_thread(changes.turn_started, session_key, turn_id, deadline),
                               CHANGES_TIMEOUT_S)
    except Exception:  # noqa: BLE001 - includes TimeoutError
        _log.warning("changes.turn_started skipped for %s/%s", session_key, turn_id, exc_info=True)


def changes_end_later(session_key: str, turn_id: int, *, delay: float = 1.5) -> asyncio.Task:
    """Close the window after a short settle so late writes (editors flushing,
    a final `tee`) land inside the turn. Detached: the turn is already done."""
    async def _run():
        try:
            await asyncio.sleep(delay)
            await asyncio.wait_for(asyncio.to_thread(changes.turn_ended, session_key, turn_id),
                                   CHANGES_TIMEOUT_S * 4)
        except Exception:  # noqa: BLE001
            _log.warning("changes.turn_ended failed for %s/%s", session_key, turn_id, exc_info=True)
    task = asyncio.create_task(_run())
    _CHANGES_TASKS.add(task)
    task.add_done_callback(_CHANGES_TASKS.discard)
    return task


# Idle keepalive for the POST tail (seconds): a `: keepalive` comment keeps
# proxies from killing the connection while the agent is thinking. Matches
# resume_route's tail loop.
_TURN_KEEPALIVE_S = 15.0


# --- Model / speed --------------------------------------------------------------

def _model_ref(rec: dict | None) -> str | None:
    """Build a gateway model ref ("provider/model") from a session record, or
    None to leave the model at the agent default. Returns None for the
    "openclaw" placeholder (legacy/bootstrap) AND when the pick already equals
    the configured default — so we only set an override when it actually
    differs (no per-turn sessions.create churn for default chats)."""
    if not rec:
        return None
    model = (rec.get("model") or "").strip()
    if not model or model == "openclaw":
        return None
    provider = (rec.get("endpoint_id") or "").strip()
    def_provider, def_model = config.default_model()
    if model == def_model and (not provider or provider in (def_provider, "openclaw")):
        return None
    return (config.gateway_model_ref(provider, model)
            if provider and provider != "openclaw" else model)


_SPEED_THINKING = {"fast": "low", "deep": "high"}


def _thinking_for_speed(speed: str | None) -> str | None:
    """Map the chat's speed setting to chat.send's per-turn thinking override.
    normal (and anything unknown) sends NO override — the default path stays
    byte-identical to pre-toggle behavior."""
    return _SPEED_THINKING.get(speed or "")


_DONE_SSE = "data: [DONE]\n\n"


def _is_done_frame(chunk: str) -> bool:
    """True only for the exact terminal marker `data: [DONE]` — NOT for a delta
    whose text merely CONTAINS the literal "[DONE]". Frames are single
    `data: <body>` SSE messages; comparing the stripped body exactly stops a
    real reply (or a message about this very code) that mentions [DONE] from
    being dropped mid-stream or cutting the tail short."""
    for line in chunk.splitlines():
        if line.startswith("data:") and line[5:].strip() == "[DONE]":
            return True
    return False


# --- Auto-title: name a fresh thread from its first message (AI + fallback) ---
# The SPA names new chats "{model} {time}" (a placeholder). On the first message
# we retitle the session — instantly to a first-line snippet, then upgraded to an
# AI title generated by the brain (ChatGPT-style). Backend-only: the Library list
# already reloads after a turn, so the new title just appears.

_TITLE_SESSION_KEY = f"{config.web_session_prefix()}-titler"
# "{base} 1:56:53 PM" / "{base} 14:05:09" — the SPA's placeholder name.
_PLACEHOLDER_RE = re.compile(r".+\s\d{1,2}:\d{2}:\d{2}(\s?[AP]M)?$", re.I)


def _needs_title(rec: dict) -> bool:
    name = (rec.get("name") or "").strip()
    if not name or name in ("New chat", "Nobody"):
        return True
    return bool(_PLACEHOLDER_RE.match(name))


def _first_chars_title(message: str, n: int = 42) -> str:
    text = (message or "").strip()
    if not text:
        return ""
    line = text.splitlines()[0].strip()
    return line if len(line) <= n else line[:n].rstrip() + "…"


def _sanitize_title(raw: str) -> str:
    if not raw:
        return ""
    line = raw.strip().splitlines()[0].strip().strip('"\'').strip()
    line = re.sub(r"^(chat title|title)\s*[:\-]\s*", "", line, flags=re.I)
    return line.rstrip(" .!,;:")[:60].strip()


async def _collect_brain_text(prompt: str, session_key: str,
                              model_ref: str | None = None) -> str:
    chunks: list[str] = []
    async for sse in bridge.stream_turn(prompt, session_key=session_key,
                                        model_ref=model_ref):
        if not sse.startswith("data:"):
            continue
        body = sse[5:].strip()
        if not body or body == "[DONE]":
            continue
        try:
            obj = json.loads(body)
        except Exception:  # noqa: BLE001
            continue
        if isinstance(obj, dict) and obj.get("delta"):
            chunks.append(obj["delta"])
    return "".join(chunks).strip()


async def _generate_ai_title(message: str) -> str:
    prompt = ("Generate a short, specific chat title (3-6 words, no quotes, no "
              "trailing punctuation) for the topic of a conversation that opens "
              f"with this message:\n\n{message[:600]}\n\nOutput ONLY the title.")
    # Local models: hit the endpoint directly (no gateway bootstrap). See
    # backend/local_llm.py — the gateway path would prefill the full ~27k Gary
    # bootstrap, which times out a title turn on a local 7B.
    if local_llm.can_route(config.TITLE_MODEL):
        raw = await local_llm.complete(config.TITLE_MODEL, prompt,
                                       max_tokens=32, temperature=0.3)
        if raw:
            return _sanitize_title(raw)
    return _sanitize_title(await _collect_brain_text(
        prompt, _TITLE_SESSION_KEY, model_ref=config.TITLE_MODEL))


# --- Turn frame utilities -------------------------------------------------------

def _wants_web(use_web: str, allow_web_search: str) -> bool:
    """The globe toggle's FIELD NAME depends on the SPA's vestigial chat/agent
    mode: `use_web` in chat mode, `allow_web_search` in agent mode (chat.js
    ~747-753). Accept both — agent mode silently lost web search before."""
    return any(v.lower() in ("true", "1", "on", "yes")
               for v in (use_web, allow_web_search))


def _sse_frame(chunk: str):
    """Parse one of the bridge's `data: {...}` SSE strings back to its dict
    (None for [DONE]/non-JSON). Used to observe what the turn relayed."""
    body = chunk[5:].strip() if chunk.startswith("data:") else ""
    if not body or body == "[DONE]":
        return None
    try:
        obj = json.loads(body)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def reply_after(history: list, brain_message: str) -> str | None:
    """Assistant text following the LAST occurrence of this turn's user message
    in the transcript — i.e. THIS turn's reply, never an earlier one."""
    idx = next((i for i in range(len(history) - 1, -1, -1)
                if history[i].get("role") == "user"
                and history[i].get("content") == brain_message), None)
    if idx is None:
        return None
    text = "\n".join(str(m.get("content") or "") for m in history[idx + 1:]
                     if m.get("role") == "assistant").strip()
    return text or None


def _turn_timing_record(run_info: dict, session_key: str, model_ref: str | None,
                        *, text_seen: bool, failed: bool,
                        thinking: str | None = None) -> dict:
    """One flat JSONL record describing where this turn's wall-clock went.
    All *_ms fields are measured from chat.send write; None = never happened."""
    timing = run_info.get("timing") or {}

    def ms(a: str, b: str) -> int | None:
        return (int((timing[b] - timing[a]) * 1000)
                if a in timing and b in timing else None)

    return {
        "ts": int(time.time()),
        "session": session_key,
        "model": model_ref or "default",
        "thinking": thinking,   # the chat.send override sent (None = normal)
        "ack_ms": ms("t_send", "t_ack"),
        "first_frame_ms": ms("t_send", "t_first_frame"),
        "first_text_ms": ms("t_send", "t_first_text"),
        "late_ms": ms("t_send", "t_late"),
        "total_ms": ms("t_send", "t_end"),
        "stalled": bool(run_info.get("stalled")),
        "retried": bool(run_info.get("retried")),
        "text_seen": text_seen,
        "failed": failed,
    }


def _log_turn_timing(record: dict) -> None:
    """Append one JSONL line to .data/turn_timings.jsonl. Telemetry must never
    break a turn: every failure is swallowed. Single-generation rotation at
    2MB keeps the file bounded on this disk-starved box."""
    with contextlib.suppress(Exception):
        path = config.DATA_DIR / "turn_timings.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > 2_000_000:
            path.replace(path.with_name(path.name + ".old"))
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")


# First checks fire fast — the reply usually already sits in the transcript
# when this poll starts (it lands seconds *before* we get here on slow turns,
# milliseconds after on fast ones). Tail stays ~10s total like the old
# 5 × 2s schedule.
_LATE_REPLY_SCHEDULE = (0.3, 0.5, 1.0, 2.0, 2.0, 2.0, 2.2)


async def _late_reply(session_key: str, brain_message: str,
                      _sleep=asyncio.sleep) -> str | None:
    """Fetch the reply that the gateway commits to the transcript only AFTER
    the run's lifecycle end (message-tool delivery — see _relay_events docs).
    Polls with fast-start backoff; returns None if nothing lands (genuinely
    textless turn)."""
    for delay_s in _LATE_REPLY_SCHEDULE:
        await _sleep(delay_s)
        try:
            data = await bridge.fetch_history(session_key)
        except Exception:  # noqa: BLE001 - transient WS trouble: keep polling
            continue
        text = reply_after(data.get("history") or [], brain_message)
        if text:
            return text
    return None


# --- The detached recorder (single writer to event_store) ----------------------

# Proof-of-life cadence while a turn records. The frontend treats a gap of
# ~2.5× this (25s) as "the pipe may be dead — reconcile".
_HB_INTERVAL_S = 10.0


async def _heartbeat(session_key: str, turn_id: int, start_ms: float) -> None:
    """Append an `hb` frame every _HB_INTERVAL_S while the turn records.
    Cancelled by record_turn's finally. Appending must never raise (same rule
    as the recorder); CancelledError passes through suppress(Exception)."""
    while True:
        await asyncio.sleep(_HB_INTERVAL_S)
        with contextlib.suppress(Exception):
            event_store.append(session_key, bridge._sse(
                {"type": "hb", "turn_id": turn_id,
                 "elapsed_ms": max(0, int(time.time() * 1000 - start_ms))}))


# session_keys whose CURRENT turn the user stopped (POST /api/chat/stop). Stop
# does not cancel record_turn's own task: it asks the gateway to abort the run,
# the agent emits its abort card, and the source then ends normally with
# [DONE]. Without this flag that path would write turn_end status "ok", and
# clients could not tell a Stop from a finished answer (the native client saw
# "ok" on the wire after Stop, 2026-11-11). Cleared at every turn start so a
# stop sent while idle never leaks into the next turn.
_STOP_REQUESTED: set[str] = set()


def mark_stop_requested(session_key: str) -> None:
    """Record that the user stopped the turn now running for `session_key`."""
    _STOP_REQUESTED.add(session_key)


async def record_turn(session_key: str, source, *, turn_tasks: dict) -> None:
    """The single writer. Drain `source` (the async generator of SSE frames for
    one turn) into `event_store`, independent of any reader. Brackets the turn
    with explicit lifecycle frames — `turn_start` first, `turn_end` (status
    ok|error|aborted) immediately BEFORE the terminal `[DONE]` — and keeps the
    durable in-flight ledger (turn_state) in step so a process death mid-turn
    is detectable on the next boot. Marks the turn active on entry and
    inactive on exit, and ALWAYS lands a terminal `[DONE]` frame so every tail
    closes cleanly — even on error or an explicit Stop (CancelledError).
    Appending must never raise into the turn.

    `turn_tasks` is app's shared _TURN_TASKS registry (passed in so this module
    never imports app back); the finished turn pops itself off it."""
    _STOP_REQUESTED.discard(session_key)  # a stale stop never aborts a new turn
    event_store.begin_turn(session_key)
    try:
        turn_id = turn_state.turn_started(session_key)
    except Exception:  # noqa: BLE001 - ledger I/O must never break the turn
        turn_id = 0
        _log.warning("turn_state.turn_started failed for session %s -- "
                     "continuing with turn_id=0", session_key, exc_info=True)

    def _append(payload: str) -> None:
        try:
            event_store.append(session_key, payload)
        except Exception:  # noqa: BLE001 - event log issue can't break the turn
            _log.warning("event_store.append failed mid-turn for session %s",
                         session_key, exc_info=True)

    end_emitted = False
    response_text = ""  # Collect assistant response for push notification

    def _append_turn_end(status: str) -> None:
        nonlocal end_emitted
        if end_emitted:
            return
        end_emitted = True
        # Sampled before turn_end/[DONE] land: subscribers unsubscribe right
        # after they receive [DONE], so this is "was anyone watching".
        _mark_unread_if_unwatched(session_key, status)
        _append(bridge._sse({"type": "turn_end", "turn_id": turn_id,
                             "status": status,
                             "ts": int(time.time() * 1000)}))
        # Send push notification for successful turns (not aborted)
        if status == "ok":
            _notify_turn_completion(session_key, response_text)

    _append(bridge._sse({"type": "turn_start", "turn_id": turn_id,
                         "session_key": session_key,
                         "ts": int(time.time() * 1000)}))
    hb_task = asyncio.create_task(
        _heartbeat(session_key, turn_id, time.time() * 1000))
    done_emitted = False
    status = "ok"
    try:
        # Inside the try/finally (not before it): changes.turn_started can be
        # slow on a cold cache (it seeds), and a Stop landing while we're still
        # awaiting it must still hit the finally below so turn_end/[DONE] and
        # the turn_state/turn_tasks cleanup are never skipped.
        await changes_begin(session_key, turn_id)
        async for chunk in source:
            # Collect response text for push notification
            try:
                frame = _sse_frame(chunk)
                if isinstance(frame, dict) and frame.get("delta") and not frame.get("thinking"):
                    response_text += frame.get("delta", "")
            except Exception:  # noqa: BLE001 - text collection never breaks streaming
                pass
            if _is_done_frame(chunk):
                # turn_end must precede [DONE] so a tail that closes on
                # [DONE] still sees the explicit boundary + status.
                # stop heartbeats the moment the turn's own [DONE] lands — the
                # finally's cancel would leave a 1-tick window for a stray hb
                # after DONE.
                hb_task.cancel()
                _append_turn_end("aborted" if session_key in _STOP_REQUESTED else "ok")
                done_emitted = True
            _append(chunk)
    except asyncio.CancelledError:
        status = "aborted"
        raise
    except Exception:
        status = "error"
        raise
    finally:
        hb_task.cancel()
        if not done_emitted:
            _append_turn_end(status)
            _append(_DONE_SSE)
        if session_key in _STOP_REQUESTED:
            status = "aborted"
        _STOP_REQUESTED.discard(session_key)
        event_store.end_turn(session_key, status)
        try:
            turn_state.turn_ended(session_key)
        except Exception:  # noqa: BLE001 - ledger I/O must never break the turn
            _log.warning("turn_state.turn_ended failed for session %s -- "
                         "continuing", session_key, exc_info=True)
        changes_end_later(session_key, turn_id)
        turn_tasks.pop(session_key, None)


def _mark_unread_if_unwatched(session_key: str, status: str) -> None:
    """A turn that ends ok/error with no live reader attached sets the session's
    unread flag, so the dot survives the app being closed. Aborted (user Stop)
    never does. Never raises into the turn."""
    try:
        if status not in ("ok", "error") or session_key in _STOP_REQUESTED:
            return
        if event_store.subscriber_count(session_key) > 0:
            return
        sid = sessions_store.id_for_session_key(session_key)
        if sid:
            sessions_store.update(sid, touch=False, unread=True)
    except Exception:  # noqa: BLE001 - unread marking must never break the turn
        _log.warning("mark unread failed for session %s", session_key,
                     exc_info=True)


def start_turn_recorder(session_key: str, source_factory, *, turn_tasks: dict):
    """Launch the detached recorder for a turn if one isn't already running for
    this session. `source_factory` is a zero-arg callable returning the turn's
    SSE async generator; it is invoked ONLY when we actually start, so a guarded
    no-op never spins up a second gateway run. Returns the recorder Task."""
    prev = turn_tasks.get(session_key)
    if prev is not None and not prev.done():
        return prev  # a turn is already recording for this session
    task = asyncio.create_task(
        record_turn(session_key, source_factory(), turn_tasks=turn_tasks))
    turn_tasks[session_key] = task
    return task


# --- The turn's SSE sources -----------------------------------------------------

async def busy_stream():
    """Short-circuit source for a POST that arrives while a turn is already
    running for this session: a failed tool card + [DONE], so the client is told
    to wait instead of silently tailing the previous turn as if it were the
    answer."""
    yield bridge._sse({"type": "tool_start", "tool": "bridge",
                       "tool_id": "busy", "command": "turn in progress",
                       "round": 1})
    yield bridge._sse({"type": "tool_output", "tool": "bridge",
                       "tool_id": "busy", "exit_code": 1,
                       "output": "A turn is already running for this chat — "
                                 "wait for it to finish, then resend."})
    yield _DONE_SSE


async def drive_turn(*, message: str, use_web: str, allow_web_search: str,
                     draft_doc, draft_selection=None, rec, session_key: str, run_info: dict,
                     chat_attachments: list, title_task,
                     active_runs: dict, spawn, auto_extract, log_turn_timing,
                     session: str = "", compose=None):
    """Produce every SSE frame for this turn (web search, the gateway relay,
    late reply, metrics, draft doc_update, DONE). This is the turn's source
    of truth; the detached recorder (`record_turn`) drains it into
    event_store and owns the turn boundary + the event ids. Readers never
    consume this directly — they tail event_store — so the turn survives any
    reader leaving.

    `active_runs` is app's _ACTIVE_RUNS (for the Stop button's server-side
    abort); `spawn`/`auto_extract`/`log_turn_timing` are app-module hooks the
    route passes in so their monkeypatch seams keep working. `session`/`compose`
    carry the msg-branch-edit feature: on the first send into a freshly-branched
    session, `compose` (app._compose_outgoing_for_session) splices the pending
    prefix's preamble into the outgoing text — passed as a hook, same reason as
    the others (no import back into app)."""
    brain_message = message
    if session and compose:
        # First send after a branch: splice the pending prefix's preamble in
        # BEFORE web-search context-building (Task 4 — a branch-first-send with
        # web search on must not drop its one-shot preamble). The search QUERY
        # below still runs on the raw `message`, not the composed preamble.
        brain_message = await compose(session, brain_message)
    text_seen = False    # any non-thinking {"delta"} relayed this turn?
    tools_seen = False   # any tool card relayed (fresh bubble needed)?
    failed = False       # bridge/agent error or user abort — no reply coming
    reply_parts: list[str] = []  # accumulated reply text (promise guard, Phase 3)
    try:
        # Web search (the composer's globe toggle — field name varies by
        # the SPA's vestigial mode, see _wants_web). Search failures
        # degrade to a visible failed tool card — never break the turn.
        if _wants_web(use_web, allow_web_search):
            s = websearch.load_settings()
            if s.get("search_provider") != "disabled":
                yield bridge._sse({"type": "tool_start", "tool": "web_search",
                                   "tool_id": "websearch",
                                   "command": message[:120], "round": 1})
                try:
                    results = await websearch.search(
                        message, int(s.get("search_result_count") or 5))
                    yield bridge._sse({
                        "type": "tool_output", "tool": "web_search",
                        "tool_id": "websearch", "exit_code": 0,
                        "output": "\n".join(f"[{i+1}] {r['title']} — {r['url']}"
                                            for i, r in enumerate(results))
                                  or "no results"})
                    if results:
                        # Build on brain_message (which may already carry the
                        # branch preamble spliced in above), NOT the raw `message`
                        # param — the search itself still queries off `message`
                        # (the websearch.search call above); only this "user text"
                        # wrapper needs the composed value so a branch-first-send
                        # with web search on doesn't silently drop its one-shot
                        # preamble (msg-branch-edit Task 4 review Critical).
                        brain_message = websearch.context_block(brain_message, results)
                except Exception as exc:  # noqa: BLE001
                    yield bridge._sse({"type": "tool_output", "tool": "web_search",
                                       "tool_id": "websearch",
                                       "output": f"web search failed: {exc}",
                                       "exit_code": 1})
        if draft_doc is not None:
            brain_message = draft_mode.wrap_message(brain_message, draft_doc, draft_selection)
        # Gary-drive: when terminal control is on for this chat, prepend a
        # per-turn capability hint + a freshly-minted token (stripped from
        # the history view in the /api/history handler below).
        # CRITICAL: bind Gary to the SAME PTY key the human panel uses — the
        # SPA chat id (rec["id"], == frontend getCurrentSessionId()), NOT the
        # gateway sessionKey. Otherwise Gary drives a different terminal than
        # the one the user sees. New/unsaved chats fall back to "global",
        # which is what the panel sends (curSession() || "global").
        terminal_key = rec["id"] if rec else "global"
        # Terminal image drops: prepend the (history-stripped) token→path map
        # and merge any pending dropped images into THIS turn's vision blocks.
        att_note = terminals.terminal_attachment_note(terminal_key)
        if att_note:
            brain_message = att_note + brain_message
        turn_attachments = chat_attachments + _terminal_attachments(terminal_key)
        if terminals.gary_mode_for_session(terminal_key):
            brain_message = terminals.gary_capability_note(terminal_key) + brain_message
        active_runs[session_key] = run_info

        async for chunk in bridge.stream_turn(brain_message, session_key=session_key,
                                              model_ref=_model_ref(rec),
                                              attachments=turn_attachments,
                                              run_info=run_info,
                                              thinking=_thinking_for_speed((rec or {}).get("speed"))):
            if _is_done_frame(chunk):
                continue  # hold DONE until the title settles, then send our own
            frame = _sse_frame(chunk)
            if isinstance(frame, dict):
                if frame.get("delta") and not frame.get("thinking"):
                    text_seen = True
                    reply_parts.append(frame["delta"])
                if frame.get("type") == "reply_reset":
                    reply_parts.clear()   # dual-output: keep only the final reply
                    # ...and forget we ever saw text. The post-reset reply can
                    # land ONLY in the transcript (message-tool delivery), never
                    # on the live stream — leaving text_seen True there strands
                    # the SPA-wiped bubble blank, because the late-reply salvage
                    # below fires only when no text was seen this turn.
                    text_seen = False
                if frame.get("type") in ("tool_start", "tool_output"):
                    tools_seen = True
                if (frame.get("exit_code") == 1
                        and frame.get("tool") in ("bridge", "agent")
                        # stall terminal card still allows the late-reply
                        # poll to salvage a transcript-landed reply.
                        and frame.get("tool_id") != "stall") \
                        or frame.get("tool_id") == "abort":
                    failed = True
            # Pure source: just yield the frame. The detached recorder
            # (`record_turn`) is the single writer to event_store; the POST
            # response and every other reader are tails of that log, so a
            # dropped reader can't stop the turn or lose mid-flight frames.
            yield chunk
        # Late delivery: the agent often replies via its `message` tool,
        # whose text lands in the transcript seconds AFTER the run's
        # lifecycle end — the live stream then carries no text at all and
        # the reply only appeared on the next refresh. Same workaround the
        # research engine needed: poll chat.history briefly and emit it.
        if not text_seen and not failed:
            late = await _late_reply(session_key, brain_message)
            if late:
                run_info.setdefault("timing", {})["t_late"] = time.monotonic()
                if tools_seen:
                    yield bridge._sse({"type": "agent_step"})  # fresh bubble
                yield bridge._sse({"delta": late})
                reply_parts.append(late)
        # Promise guard (Phase 3): a reply that promises a follow-up with
        # nothing registered gets a visible warning instead of silence.
        if not failed:
            try:
                phrase = promise_guard.check_turn(session_key, "".join(reply_parts))
                if phrase:
                    yield bridge._sse({"type": "promise_warning",
                                       "phrase": phrase[:80]})
                    promise_guard.record_warning(
                        session_key,
                        (turn_state.inflight_for(session_key) or {}).get("turn_id"),
                        phrase[:80])
                    # ...and don't stop at a passive card: schedule a turn that
                    # brings Gary back on his own so the promise doesn't die
                    # silently until Frank speaks again.
                    promise_guard.schedule_self_wake(session_key, phrase)
            except Exception:  # noqa: BLE001 - guard never breaks the turn
                _log.warning("promise_guard emission failed", exc_info=True)
        # Final turn metrics: the vendor SPA renders a footer time from a
        # {type:"metrics"} frame (chatRenderer.displayMetrics) that its
        # original backends sent and we never did. response_time prefers
        # t_late over t_end — that's when the user actually saw the reply.
        # No token/cost fields: the gateway doesn't expose usage, and
        # displayMetrics degrades to a plain "12.3s" without them.
        timing = run_info.get("timing") or {}
        if "t_send" in timing and not failed:
            t_done = timing.get("t_late") or timing.get("t_end") or time.monotonic()
            data = {"response_time": round(t_done - timing["t_send"], 1)}
            if "t_first_text" in timing:  # pre-text wait = thinking + prep
                data["agent_model_wait_time"] = round(
                    timing["t_first_text"] - timing["t_send"], 1)
            if _model_ref(rec):
                data["model"] = _model_ref(rec)
            yield bridge._sse({"type": "metrics", "data": data})
    finally:
        active_runs.pop(session_key, None)
        # begin_turn/end_turn + event_store.append are owned by the detached
        # recorder (record_turn), NOT this source generator.
        log_turn_timing(_turn_timing_record(
            run_info, session_key, _model_ref(rec),
            text_seen=text_seen, failed=failed,
            thinking=_thinking_for_speed((rec or {}).get("speed"))))
        if draft_doc is not None:
            try:
                update = draft_mode.post_turn_payload(draft_doc)
                if update:
                    # NOTE: a yield in finally is deliberate (matches _DONE_SSE
                    # below). On client disconnect (GeneratorExit) the frame is
                    # silently discarded — the browser refetches the doc on
                    # session reopen, so no state is lost.
                    yield bridge._sse(update)
            except Exception:  # noqa: BLE001 - never break the turn close
                _log.warning("draft_mode.post_turn_payload failed for doc %s",
                             draft_doc.get("id"), exc_info=True)
        if title_task is not None:
            try:
                ai = await asyncio.wait_for(title_task, timeout=12)
                if ai:
                    sessions_store.update(rec["id"], name=ai)
            except Exception:  # noqa: BLE001 - keep the first-chars fallback
                _log.warning("AI title generation/sessions_store.update failed "
                             "for session %s", rec["id"], exc_info=True)
                title_task.cancel()
            # Mirror the final title (AI, or the first-chars fallback) into the
            # gateway label so OpenClaw clients stop showing the raw key. Done
            # here, after the turn, because the gateway session now exists.
            titled = sessions_store.get(rec["id"]) or {}
            if titled.get("name"):
                spawn(gateway_label.sync(session_key, titled["name"]))
            # Spec 6.1: file the freshly titled thread into a project off the
            # turn's critical path. file_session reads the current title from
            # the record and never raises.
            spawn(project_classify.file_session(rec["id"], message))
        # Touch the session's `updated` stamp so the semantic-search reindex
        # re-embeds this turn. It's otherwise bumped only on metadata edits
        # (title/rename/archive), so every message after a chat is first
        # titled would be invisible to search — the incremental reindex keys
        # its skip check on exactly this stamp.
        if rec:
            try:
                sessions_store.update(rec["id"])
            except Exception:  # noqa: BLE001 - never break the turn close
                _log.warning("sessions_store.update (touch) failed for session %s",
                             rec["id"], exc_info=True)
        # Auto-extract memories (gated inside: toggle pref + cooldown).
        spawn(auto_extract(session_key))
        yield _DONE_SSE


async def post_tail(*, session_key: str, cursor, queue):
    """Replay this turn's events (everything after `cursor`), then live-tail
    new events until [DONE]. Dedupes the replay/live overlap by seq, emits a
    keepalive on idle, and always unsubscribes. Mirrors resume_route's tail
    but terminates at [DONE] (the POST closes when the turn finishes)."""
    replayed_max = -1
    try:
        for eid, payload in event_store.since(session_key, cursor):
            yield f"id: {eid}\n{payload}"
            try:
                replayed_max = max(replayed_max, int(eid))
            except (TypeError, ValueError):
                pass
            if _is_done_frame(payload):
                return
        while True:
            try:
                eid, payload = await asyncio.wait_for(
                    queue.get(), timeout=_TURN_KEEPALIVE_S)
            except asyncio.TimeoutError:
                yield ": keepalive\n\n"  # keep proxies from killing the idle conn
                continue
            try:
                seq = int(eid)
            except (TypeError, ValueError):
                seq = None
            if seq is not None and seq <= replayed_max:
                continue  # already sent during backlog replay
            if seq is not None:
                replayed_max = seq
            yield f"id: {eid}\n{payload}"
            if _is_done_frame(payload):
                return
    finally:
        event_store.unsubscribe(session_key, queue)


def _notify_turn_completion(session_key: str, response_text: str) -> None:
    """Schedule a push notification for turn completion (via fire-and-forget).
    Never raises."""
    try:
        if not push.supported():
            return

        # Resolve session_key to session_id
        session_id = sessions_store.id_for_session_key(session_key)
        if not session_id:
            return

        # Get session name for title
        session_rec = sessions_store.get(session_id)
        title = (session_rec.get("name") if session_rec else None) or "Gary"
        # Truncate title to ~30 chars to leave room for other info
        title = title[:30]

        # Extract first ~100 chars of response for body
        body = (response_text or "").strip()[:100]
        if not body:
            body = "(assistant response)"

        # Build payload
        payload = {
            "title": title,
            "body": body,
            "kind": "turn",
            "session_id": session_id,
            "tag": f"session-{session_id}",
            "badge": push.unseen_count(),  # turn never increments badge
        }

        # Spawn async send (fire-and-forget)
        async def _send():
            try:
                await push.send(payload)
            except Exception:  # noqa: BLE001 - push failure never breaks turns
                _log.debug("push notification send failed for session %s", session_id,
                          exc_info=True)

        from . import app as app_module  # deferred: app imports this module
        app_module._spawn(_send())
    except Exception:  # noqa: BLE001 - push failures never break turn completion
        _log.debug("turn push notification setup failed", exc_info=True)

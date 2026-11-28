"""Siri bridge: iOS Shortcuts talk to Gary through here, and every conversation
becomes a normal workspace thread Frank can open and continue in the app.

    POST /api/siri/ask    {"text": "...", "thread": "<id or empty>"}
                          -> {"thread": "<id>", "reply": "<speakable text>", "ok": bool}
    POST /api/siri/sweep  archive Siri threads nobody opened for SWEEP_DAYS days

Why a bridge instead of the Shortcut calling the gateway directly:
  * the Shortcut carries no gateway password (it only reaches this app),
  * Siri turns use the app's own WS path, so a thread continues seamlessly in the app,
  * a thread is created in the registry (sessions_store) so it shows up in the
    sidebar as "🎙 Siri · <topic>", keyed `agent:siri:web-<id>`,
  * schedule context rides in the user turn, never the system prompt (a changing
    system prompt restarts the warm claude process = a cold start),
  * the reply is cleaned for speech here, so fixes never need a re-signed Shortcut,
  * every request is logged to DATA_DIR/siri_requests.jsonl.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from pathlib import Path

from fastapi import APIRouter, Body
from fastapi.responses import JSONResponse

from . import chat_turn, config, projects_store, sessions_store

log = logging.getLogger(__name__)
router = APIRouter()

PLACEHOLDER = "🎙 Siri"
TITLE_PREFIX = "🎙 Siri · "
AGENTS = {"siri", "main"}
SWEEP_DAYS = 3
NOW_FILE = Path.home() / ".openclaw/workspace-siri/NOW.md"
NOW_MAX_AGE_S = 45 * 60
GATEWAY_TIMEOUT_S = 110
FALLBACK_REPLY = "Gary didn't answer. Try again in a minute."

# Quiet sources: voice devices whose threads should not crowd the sidebar. Each
# thread is filed into an ARCHIVED project (hidden from every list, still
# searchable, browsable from Settings > Projects) and never gets an unread dot.
QUIET_SOURCES = {
    "garydot": {"placeholder": "🔊 Gary Dot", "prefix": "🔊 Gary Dot · ", "project": "Gary Dot"},
}


def _quiet_project_id(name: str) -> str | None:
    try:
        p = projects_store.find_by_name(name) or projects_store.create(name, archived=True)
        return p.get("id")
    except Exception as e:  # noqa: BLE001 - filing is best effort, never block a reply
        log.warning("siri quiet project %r unavailable: %s", name, e)
        return None

_CONTEXT_RE = re.compile(
    r"\A(?:\[[^\]\n]{0,60}\]\s*)?\[Siri context[^\]\n]*\].*?Frank said:\s*", re.S)


def strip_context_block(content):
    """History display: drop the schedule block (and the gateway's timestamp
    envelope in front of it) so threads show only what Frank said."""
    if not isinstance(content, str) or "[Siri context" not in content[:120]:
        return content
    return _CONTEXT_RE.sub("", content, count=1)


# --- schedule context ----------------------------------------------------------

def _schedule_line() -> str:
    """One compact line from NOW.md (refreshed every 10 min by siri-now.timer)."""
    try:
        if time.time() - NOW_FILE.stat().st_mtime > NOW_MAX_AGE_S:
            return ""
        text = NOW_FILE.read_text()
    except OSError:
        return ""
    parts: list[str] = []
    for label in ("Today", "Tomorrow"):
        m = re.search(r"## " + label + r",? ?([^\n]*)\n(.*?)(?=\n## |\Z)", text, re.S)
        day = m.group(1).strip() if m else ""
        items = []
        for ln in (m.group(2).splitlines() if m else []):
            ln = ln.strip()
            if ln.startswith("- ") and "Nothing scheduled" not in ln:
                items.append(re.sub(r"\s*\([^()]*\)\s*$", "", ln[2:]))
        head = f"{label} ({day})" if day else label
        if items:
            parts.append(f"{head}, {len(items)} event{'s' if len(items) != 1 else ''}: " + "; ".join(items))
        else:
            parts.append(f"{head}: nothing scheduled")
    return ". ".join(parts)


def build_message(text: str) -> str:
    sched = _schedule_line()
    head = "[Siri context, not spoken by Frank]"
    if sched:
        head += f" Schedule (Eastern). {sched}."
    return f"{head}\nFrank said: {text}"


# --- speech cleanup ------------------------------------------------------------

def clean_for_speech(text: str, limit: int = 1200) -> str:
    t = text or ""
    t = re.sub(r"```.*?```", " ", t, flags=re.S)
    t = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", t)          # [label](url) -> label
    t = re.sub(r"https?://\S+", "", t)
    t = re.sub(r"(?im)^\s*(\*\*)?next step(\*\*)?\s*[:\-].*$", "", t)  # "Next step:" closers
    t = re.sub(r"(?m)^\s*#{1,6}\s*", "", t)
    t = re.sub(r"(?m)^\s*(?:[-*•]|\d+[.)])\s+", "", t)  # bullets / numbering
    t = re.sub(r"[*_`]{1,3}", "", t)
    t = t.replace("—", ", ").replace("–", ", ")
    t = re.sub(r"\s*\n+\s*", ". ", t.strip())
    t = re.sub(r"\.(\s*\.)+", ".", t)
    t = re.sub(r"\s{2,}", " ", t).strip()
    if len(t) > limit:
        cut = t[:limit]
        t = cut[: cut.rfind(". ") + 1] or cut
    return t


# --- request log ---------------------------------------------------------------

def _log(rec: dict) -> None:
    try:
        path = config.DATA_DIR / "siri_requests.jsonl"  # read at call time (tests swap DATA_DIR)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        log.warning("siri log write failed", exc_info=True)


# --- gateway call --------------------------------------------------------------

async def _ask_gateway(session_key: str, agent: str, message: str) -> str:
    """One turn over the gateway WebSocket (bridge.stream_turn), the exact path the
    app's own chat uses. NOT the HTTP /v1/chat/completions endpoint: that path has a
    different message policy, so alternating HTTP (Siri) and WS (app) turns on one
    session key resets the native Claude session and Gary forgets the thread.
    The agent is chosen by the session key prefix (agent:siri:web-... / agent:main:web-...)."""
    text = await asyncio.wait_for(chat_turn._collect_brain_text(message, session_key), GATEWAY_TIMEOUT_S)
    if not text.strip():
        raise RuntimeError("empty reply from gateway")
    return text


_TASKS: set = set()  # strong refs so fire-and-forget titlers are not garbage collected


def _spawn(coro) -> None:
    t = asyncio.create_task(coro)
    _TASKS.add(t)
    t.add_done_callback(_TASKS.discard)


async def _upgrade_title(sid: str, text: str, provisional: str, prefix: str = TITLE_PREFIX) -> None:
    """Swap the snippet title for the app's AI topic title when the titler answers.
    Never raises; if the titler is down (e.g. its local model is wedged) the
    snippet title simply stays."""
    try:
        title = await asyncio.wait_for(chat_turn._generate_ai_title(text), 45)
    except Exception:  # noqa: BLE001
        log.warning("siri AI title unavailable for %s; keeping snippet title", sid)
        return
    rec = sessions_store.get(sid)
    if title and rec and (rec.get("name") or "").strip() == provisional:
        sessions_store.update(sid, name=prefix + title, touch=False)


# --- routes --------------------------------------------------------------------

@router.post("/api/siri/ask")
async def siri_ask(payload: dict = Body(default=None)):
    payload = payload or {}
    text = str(payload.get("text") or "").strip()[:4000]
    agent = str(payload.get("agent") or "siri").strip()
    if agent not in AGENTS:
        agent = "siri"
    if not text:
        return JSONResponse(status_code=400, content={"ok": False, "reply": "I didn't catch that.", "thread": ""})

    quiet = QUIET_SOURCES.get(str(payload.get("source") or "").strip().lower())
    placeholder = quiet["placeholder"] if quiet else PLACEHOLDER
    prefix = quiet["prefix"] if quiet else TITLE_PREFIX

    sid = str(payload.get("thread") or "").strip()
    rec = sessions_store.get(sid) if sid else None
    created = rec is None
    if created:
        rec = sessions_store.create(name=placeholder, agent=agent)
        sid = rec["id"]
        if quiet:
            pid = _quiet_project_id(quiet["project"])
            if pid:
                sessions_store.update(sid, folder=pid, touch=False)

    t0 = time.time()
    ok, err = True, ""
    try:
        raw = await _ask_gateway(rec["sessionKey"], agent, build_message(text))
        reply = clean_for_speech(raw) or "Done."
    except Exception as e:  # noqa: BLE001 - always hand Siri something speakable
        ok, err, reply = False, f"{type(e).__name__}: {e}"[:200], FALLBACK_REPLY
        log.warning("siri ask failed for %s: %s", sid, err)
    ms = int((time.time() - t0) * 1000)

    # Surface the thread: bump `updated`, show the unread dot until Frank opens it.
    # Quiet sources stay filed away with no dot.
    sessions_store.update(sid, unread=not quiet)
    if ok and (rec.get("name") or "").strip() == placeholder:
        snippet = chat_turn._first_chars_title(text, 40)
        if snippet:
            prov = prefix + snippet
            sessions_store.update(sid, name=prov, touch=False)
            _spawn(_upgrade_title(sid, text, prov, prefix))
    _log({"ts": int(time.time()), "thread": sid, "agent": agent, "new": created, "ok": ok,
          "source": "garydot" if quiet else "siri",
          "ms": ms, "in_chars": len(text), "out_chars": len(reply), "err": err})
    return {"ok": ok, "thread": sid, "reply": reply}


@router.post("/api/siri/sweep")
async def siri_sweep():
    """Archive Siri threads untouched for SWEEP_DAYS and never opened since the
    last Siri turn (unread still set). Opened, starred, or filed threads stay."""
    cutoff = int(time.time() * 1000) - SWEEP_DAYS * 86400 * 1000
    archived = 0
    for s in sessions_store.list_sessions():
        if not str(s.get("sessionKey", "")).startswith("agent:siri:web-"):
            continue
        if s.get("archived") or s.get("important") or s.get("folder"):
            continue
        if s.get("updated", 0) < cutoff and s.get("unread"):
            sessions_store.update(s["id"], archived=True, touch=False)
            archived += 1
    return {"ok": True, "archived": archived}

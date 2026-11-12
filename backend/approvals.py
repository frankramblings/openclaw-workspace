"""Approval Inbox: one durable queue of proposed actions.

Anything (an agent, a skill, a zero-LLM script) files a proposal through
`bin/approval` or POST /api/approvals. Frank sees pending items in the
Approvals tab, gets a web push, and taps Approve, Edit then Approve, or
Reject. The requester polls `status`/`wait` and performs the action itself
once approved (using `edited_draft` when present).

The inbox gates the REQUESTER; it does not do the work. Handlers are an
optional convenience for scripts that cannot wait, and they are a closed
registry in code (HANDLERS). Nothing in a proposal payload is ever executed.

Store: one JSON file under DATA_DIR/approvals/store.json, same pattern as
push.py / followup.py: process lock, fsutil.load_json_guarded + atomic
replace, load-modify-save. History is capped at HISTORY_CAP decided items.
"""
from __future__ import annotations

import asyncio
import hmac
import logging
import os
import re
import subprocess
import threading
import time
import uuid

from fastapi import APIRouter, Body, Request
from fastapi.responses import JSONResponse

from . import config, fsutil, push

_log = logging.getLogger(__name__)

_LOCK = threading.Lock()
SCHEMA_VERSION = 1

KINDS = ("message_send", "email_send", "post_publish", "file_write", "spend", "generic")
RISKS = ("low", "medium", "high")
PENDING = "pending"
DECIDED = ("approved", "rejected", "expired", "executed", "failed")
STATUSES = (PENDING,) + DECIDED

TITLE_MAX = 200
SUMMARY_MAX = 2000
DRAFT_TEXT_MAX = 20_000
NOTE_MAX = 500
SOURCE_MAX = 200
RESULT_MAX = 2000
DEFAULT_EXPIRES_H = 72
MAX_EXPIRES_H = 24 * 30
HISTORY_CAP = 500
PUSH_DEBOUNCE_MS = 60_000


class BadRequest(ValueError):
    pass


# ---------------------------------------------------------------------------
# store
# ---------------------------------------------------------------------------
def _store_file():
    return config.DATA_DIR / "approvals" / "store.json"


def _now_ms() -> int:
    return int(time.time() * 1000)


def _load() -> dict:
    data = fsutil.load_json_guarded(_store_file(), {"proposals": []}, logger=_log)
    if not isinstance(data, dict) or not isinstance(data.get("proposals"), list):
        data = {"proposals": []}
    return data


def _save(data: dict) -> None:
    data["schema_version"] = SCHEMA_VERSION
    _store_file().parent.mkdir(parents=True, exist_ok=True)
    fsutil.atomic_write_json(_store_file(), data)


def _trim_history(data: dict) -> None:
    """Keep every pending item plus the newest HISTORY_CAP decided items."""
    items = data.get("proposals", [])
    pending = [p for p in items if p.get("status") == PENDING]
    # reversed() first: the sort is stable, so same-millisecond decisions keep
    # the later-filed item ahead instead of falling back to oldest-first.
    decided = [p for p in reversed(items) if p.get("status") != PENDING]
    decided.sort(key=lambda p: p.get("updated_ms", 0), reverse=True)
    keep = {id(p) for p in pending} | {id(p) for p in decided[:HISTORY_CAP]}
    # Filter in place of a rebuild so the file stays in filing order, which is
    # what the tie-break above (and in list_items) relies on.
    data["proposals"] = [p for p in items if id(p) in keep]


def _find(data: dict, pid: str) -> dict | None:
    for p in data.get("proposals", []):
        if p.get("id") == pid:
            return p
    return None


def _sweep_expired(data: dict, now_ms: int) -> bool:
    """Flip pending items past expires_ms to `expired`. Returns True if any changed."""
    changed = False
    for p in data.get("proposals", []):
        if p.get("status") == PENDING and p.get("expires_ms") and now_ms >= p["expires_ms"]:
            p["status"] = "expired"
            p["updated_ms"] = now_ms
            p["decision"] = {"by": "system", "at_ms": now_ms, "note": "expired"}
            changed = True
    return changed


# ---------------------------------------------------------------------------
# validation
# ---------------------------------------------------------------------------
def _str(value, name: str, *, max_len: int, required: bool = False) -> str:
    if value is None:
        if required:
            raise BadRequest(f"{name} is required")
        return ""
    if not isinstance(value, str):
        raise BadRequest(f"{name} must be a string")
    s = value.strip()
    if required and not s:
        raise BadRequest(f"{name} is required")
    if len(s) > max_len:
        raise BadRequest(f"{name} is over {max_len} characters")
    return s


def _draft(value) -> dict | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise BadRequest("draft must be an object")
    out = {}
    for key, cap in (("text", DRAFT_TEXT_MAX), ("to", SOURCE_MAX), ("subject", TITLE_MAX)):
        if key in value and value[key] is not None:
            out[key] = _str(value[key], f"draft.{key}", max_len=cap)
    return out


def validate_proposal(body: dict) -> dict:
    """Validate and normalize a create body. Raises BadRequest."""
    if not isinstance(body, dict):
        raise BadRequest("body must be a JSON object")
    kind = _str(body.get("kind"), "kind", max_len=40) or "generic"
    if kind not in KINDS:
        raise BadRequest(f"kind must be one of {', '.join(KINDS)}")
    risk = _str(body.get("risk"), "risk", max_len=10) or "low"
    if risk not in RISKS:
        raise BadRequest(f"risk must be one of {', '.join(RISKS)}")
    handler = _str(body.get("handler"), "handler", max_len=40) or "none"
    if handler not in HANDLERS:
        raise BadRequest(f"unknown handler '{handler}'; registered: {', '.join(sorted(HANDLERS))}")
    handler_args = body.get("handler_args")
    if handler_args is not None and not isinstance(handler_args, dict):
        raise BadRequest("handler_args must be an object")
    handler_args = HANDLERS[handler].validate(handler_args or {})
    hours = body.get("expires_hours", DEFAULT_EXPIRES_H)
    try:
        hours = float(hours)
    except (TypeError, ValueError):
        raise BadRequest("expires_hours must be a number") from None
    if not (0 < hours <= MAX_EXPIRES_H):
        raise BadRequest(f"expires_hours must be between 0 and {MAX_EXPIRES_H}")
    return {
        "source": _str(body.get("source"), "source", max_len=SOURCE_MAX) or "unknown",
        "session_key": _str(body.get("session_key"), "session_key", max_len=SOURCE_MAX),
        "kind": kind,
        "title": _str(body.get("title"), "title", max_len=TITLE_MAX, required=True),
        "summary": _str(body.get("summary"), "summary", max_len=SUMMARY_MAX, required=True),
        "draft": _draft(body.get("draft")),
        "risk": risk,
        "expires_hours": hours,
        "handler": handler,
        "handler_args": handler_args,
    }


# ---------------------------------------------------------------------------
# handlers (closed registry)
# ---------------------------------------------------------------------------
class Handler:
    name = "none"

    def validate(self, args: dict) -> dict:
        return {}

    def run(self, proposal: dict) -> str:
        """Perform the action. Returns a short result string; raises on failure."""
        return "recorded"


_E164 = re.compile(r"^\+[1-9]\d{6,14}$")


class SignalSendHandler(Handler):
    """Send draft.text to Frank (or `to`) via the existing bin/signal-notify.

    signal-notify takes exactly one positional argument (the message) and
    reads the recipient from the SIGNAL_TO env var, so that is how `to` is
    passed. Nothing from the proposal is ever interpreted by a shell."""

    name = "signal_send"
    DEFAULT_BIN = os.path.expanduser("~/.openclaw/workspace/bin/signal-notify")

    def validate(self, args: dict) -> dict:
        to = args.get("to")
        if to is not None:
            if not isinstance(to, str) or not _E164.match(to.strip()):
                raise BadRequest("handler_args.to must be an E.164 number like +16175551234")
            return {"to": to.strip()}
        return {}

    def run(self, proposal: dict) -> str:
        draft = proposal.get("edited_draft") or proposal.get("draft") or {}
        text = (draft.get("text") or "").strip()
        if not text:
            raise RuntimeError("draft.text is empty; nothing to send")
        binary = os.environ.get("APPROVAL_SIGNAL_NOTIFY") or self.DEFAULT_BIN
        if not os.access(binary, os.X_OK):
            raise RuntimeError(f"signal-notify not found at {binary}")
        env = dict(os.environ)
        to = (proposal.get("handler_args") or {}).get("to") or draft.get("to")
        if to and _E164.match(str(to)):
            env["SIGNAL_TO"] = str(to)
        r = subprocess.run([binary, text], capture_output=True, text=True, timeout=45, env=env)
        if r.returncode != 0:
            raise RuntimeError((r.stderr or r.stdout or f"exit {r.returncode}").strip()[:RESULT_MAX])
        return "sent via signal-notify" + (f" to {to}" if to else "")


HANDLERS: dict[str, Handler] = {
    "none": Handler(),
    "signal_send": SignalSendHandler(),
}


# ---------------------------------------------------------------------------
# public store API
# ---------------------------------------------------------------------------
def create(fields: dict) -> dict:
    """Persist a validated proposal (see validate_proposal). Returns the record."""
    now = _now_ms()
    rec = {
        "id": uuid.uuid4().hex[:10],
        "created_ms": now,
        "updated_ms": now,
        "source": fields["source"],
        "session_key": fields.get("session_key") or "",
        "kind": fields["kind"],
        "title": fields["title"],
        "summary": fields["summary"],
        "draft": fields.get("draft"),
        "risk": fields["risk"],
        "expires_ms": now + int(fields["expires_hours"] * 3600 * 1000),
        "status": PENDING,
        "edited_draft": None,
        "decision": None,
        "handler": fields["handler"],
        "handler_args": fields.get("handler_args") or {},
        "result": "",
    }
    with _LOCK:
        data = _load()
        data["proposals"].append(rec)
        _trim_history(data)
        _save(data)
    _log.info("approval proposed %s kind=%s risk=%s source=%s", rec["id"], rec["kind"],
              rec["risk"], rec["source"])
    return dict(rec)


def get(pid: str) -> dict | None:
    with _LOCK:
        data = _load()
        if _sweep_expired(data, _now_ms()):
            _save(data)
        p = _find(data, pid)
        return dict(p) if p else None


def list_items(status: str = "pending") -> list[dict]:
    """`pending` or `history` (everything decided), newest first."""
    with _LOCK:
        data = _load()
        if _sweep_expired(data, _now_ms()):
            _save(data)
        items = data["proposals"]
    if status == "history":
        out = [p for p in reversed(items) if p.get("status") != PENDING]
        out.sort(key=lambda p: p.get("updated_ms", 0), reverse=True)
    else:
        out = [p for p in reversed(items) if p.get("status") == PENDING]
        out.sort(key=lambda p: p.get("created_ms", 0), reverse=True)
    return [dict(p) for p in out]


def pending_count() -> int:
    with _LOCK:
        data = _load()
        if _sweep_expired(data, _now_ms()):
            _save(data)
        return sum(1 for p in data["proposals"] if p.get("status") == PENDING)


class Conflict(Exception):
    def __init__(self, status: str):
        super().__init__(status)
        self.status = status


def _decide(pid: str, new_status: str, *, note: str, edited_draft: dict | None) -> dict:
    """pending -> new_status under the lock. Raises KeyError / Conflict."""
    now = _now_ms()
    with _LOCK:
        data = _load()
        _sweep_expired(data, now)
        p = _find(data, pid)
        if p is None:
            raise KeyError(pid)
        if p.get("status") != PENDING:
            raise Conflict(p.get("status"))
        p["status"] = new_status
        p["updated_ms"] = now
        p["decision"] = {"by": "frank", "at_ms": now, "note": note}
        if edited_draft is not None:
            p["edited_draft"] = edited_draft
        _save(data)
        return dict(p)


def _record_result(pid: str, status: str, result: str) -> dict | None:
    with _LOCK:
        data = _load()
        p = _find(data, pid)
        if p is None:
            return None
        p["status"] = status
        p["result"] = (result or "")[:RESULT_MAX]
        p["updated_ms"] = _now_ms()
        _save(data)
        return dict(p)


def approve(pid: str, *, note: str = "", edited_draft: dict | None = None) -> dict:
    """Approve a pending item, then run its registered handler (if any).

    Approving an already decided item raises Conflict with the current status,
    so a handler can never run twice. Handler failure sets `failed` with the
    error in `result`; there is no retry."""
    rec = _decide(pid, "approved", note=note, edited_draft=edited_draft)
    _log.info("approval %s approved%s", pid, " (edited)" if edited_draft else "")
    handler = HANDLERS.get(rec.get("handler") or "none")
    if handler is None or handler.name == "none":
        return rec
    try:
        result = handler.run(rec)
    except Exception as exc:  # noqa: BLE001 - any handler error is the proposal's failure
        _log.warning("approval %s handler %s failed: %s", pid, handler.name, exc)
        return _record_result(pid, "failed", f"{handler.name}: {exc}") or rec
    _log.info("approval %s handler %s executed", pid, handler.name)
    return _record_result(pid, "executed", result) or rec


def reject(pid: str, *, note: str = "") -> dict:
    rec = _decide(pid, "rejected", note=note, edited_draft=None)
    _log.info("approval %s rejected", pid)
    return rec


# ---------------------------------------------------------------------------
# push with debounce
# ---------------------------------------------------------------------------
class PushDebouncer:
    """At most one push per `window_ms`. The first proposal in a quiet window
    pushes immediately; later arrivals inside the window are counted and a
    single "N items waiting" push fires when the window closes.

    Pure decision logic so tests can drive it with a fake clock:
    arrive(now) -> "send" | "defer"; flush(now) -> True if the deferred push
    is due. `deferred` is how many arrivals were folded into it."""

    def __init__(self, window_ms: int = PUSH_DEBOUNCE_MS):
        self.window_ms = window_ms
        self.last_sent_ms: int | None = None
        self.deferred = 0

    def arrive(self, now_ms: int) -> str:
        if self.last_sent_ms is None or now_ms - self.last_sent_ms >= self.window_ms:
            self.last_sent_ms = now_ms
            self.deferred = 0
            return "send"
        self.deferred += 1
        return "defer"

    def due_in_ms(self, now_ms: int) -> int:
        if self.last_sent_ms is None:
            return 0
        return max(0, self.last_sent_ms + self.window_ms - now_ms)

    def flush(self, now_ms: int) -> int:
        """If a deferred push is due, mark it sent and return the folded count (0 = nothing)."""
        if self.deferred and self.due_in_ms(now_ms) == 0:
            n = self.deferred
            self.deferred = 0
            self.last_sent_ms = now_ms
            return n
        return 0


_debounce = PushDebouncer()
_flush_task: asyncio.Task | None = None


def _payload(title: str, body: str, pid: str | None) -> dict:
    # `badge` mirrors task_push._payload: the service worker runs
    # setAppBadge/clearAppBadge off this field on every push, so it must carry
    # the real unseen count rather than a hardcoded 0.
    out = {"title": title, "body": body, "kind": "approval",
           "tag": f"approval-{pid}" if pid else "approval-batch",
           "url": "/#approvals", "badge": push.unseen_count()}
    if pid:
        out["approval_id"] = pid  # native app routes the tap + Approve/Reject actions on this
    return out


def _first_line(text: str) -> str:
    for line in (text or "").splitlines():
        if line.strip():
            return line.strip()[:200]
    return ""


async def notify_new(rec: dict) -> None:
    """Push for a new pending proposal, honoring the debounce window."""
    global _flush_task
    now = _now_ms()
    if _debounce.arrive(now) == "send":
        await push.send(_payload(rec["title"], _first_line(rec["summary"]), rec["id"]))
        return
    if _flush_task is None or _flush_task.done():
        _flush_task = asyncio.create_task(_flush_later(_debounce.due_in_ms(now) / 1000))


async def _flush_later(delay_s: float) -> None:
    await asyncio.sleep(delay_s)
    n = _debounce.flush(_now_ms())
    if not n:
        return
    pending = pending_count()
    if pending <= 0:
        return  # everything decided meanwhile; never push for decided items
    await push.send(_payload(f"{pending} approvals waiting",
                             f"{n} new since the last notification", None))


def reset_for_tests() -> None:
    global _debounce, _flush_task
    _debounce = PushDebouncer()
    _flush_task = None


# ---------------------------------------------------------------------------
# routes
# ---------------------------------------------------------------------------
router = APIRouter()


def _authorized(request: Request) -> bool:
    """Same local-script token contract as followup.py: FOLLOWUP_TOKEN (falls
    back to WORKSPACE_AUTH_TOKEN); unset means open, which is this deploy's
    loopback + Tailscale Serve posture."""
    tok = config.followup_token()
    if not tok:
        return True
    provided = (request.headers.get("x-workspace-token") or "").strip()
    if not provided:
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            provided = auth[7:].strip()
    return bool(provided) and hmac.compare_digest(provided.encode(), tok.encode())


def _public(rec: dict) -> dict:
    return rec


@router.post("/api/approvals")
async def create_route(request: Request, body: dict = Body(default=None)):
    if not _authorized(request):
        return JSONResponse(status_code=401, content={"error": "bad token"})
    try:
        fields = validate_proposal(body or {})
    except BadRequest as exc:
        return JSONResponse(status_code=400, content={"error": str(exc)})
    rec = create(fields)
    try:
        await notify_new(rec)
    except Exception:  # noqa: BLE001 - push failure never blocks a proposal
        _log.warning("approval push failed for %s", rec["id"], exc_info=True)
    return {"id": rec["id"], "status": rec["status"], "proposal": _public(rec)}


@router.get("/api/approvals/count")
async def count_route():
    return {"pending": pending_count()}


@router.get("/api/approvals")
async def list_route(status: str = "pending"):
    status = (status or "pending").strip().lower()
    if status not in ("pending", "history"):
        return JSONResponse(status_code=400, content={"error": "status must be pending or history"})
    items = list_items(status)
    return {"status": status, "items": [_public(p) for p in items], "count": len(items)}


@router.get("/api/approvals/{pid}")
async def get_route(pid: str):
    rec = get(pid)
    if rec is None:
        return JSONResponse(status_code=404, content={"error": "no such proposal"})
    return _public(rec)


def _note(body) -> str:
    note = (body or {}).get("note") if isinstance(body, dict) else None
    return _str(note, "note", max_len=NOTE_MAX)


@router.post("/api/approvals/{pid}/approve")
async def approve_route(pid: str, body: dict = Body(default=None)):
    try:
        note = _note(body)
        edited = _draft((body or {}).get("edited_draft")) if isinstance(body, dict) else None
    except BadRequest as exc:
        return JSONResponse(status_code=400, content={"error": str(exc)})
    try:
        # Handlers may block (subprocess); keep the event loop free.
        rec = await asyncio.to_thread(approve, pid, note=note, edited_draft=edited)
    except KeyError:
        return JSONResponse(status_code=404, content={"error": "no such proposal"})
    except Conflict as exc:
        return JSONResponse(status_code=409, content={"error": "already decided", "status": exc.status})
    return _public(rec)


@router.post("/api/approvals/{pid}/reject")
async def reject_route(pid: str, body: dict = Body(default=None)):
    try:
        note = _note(body)
    except BadRequest as exc:
        return JSONResponse(status_code=400, content={"error": str(exc)})
    try:
        rec = reject(pid, note=note)
    except KeyError:
        return JSONResponse(status_code=404, content={"error": "no such proposal"})
    except Conflict as exc:
        return JSONResponse(status_code=409, content={"error": "already decided", "status": exc.status})
    return _public(rec)

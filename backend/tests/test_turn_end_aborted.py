"""A user Stop must end the turn with turn_end status "aborted", not "ok".

Stop does not cancel record_turn's own task. POST /api/chat/stop asks the
gateway to abort the run, the agent emits its abort card, and the turn's source
then finishes normally with [DONE]. Before this fix record_turn wrote status
"ok" on that path, so a client could not tell a Stop from a finished answer.
"""
import json

import anyio
import pytest

from backend import app as app_module
from backend import bridge, chat_turn, event_store


@pytest.fixture(autouse=True)
def _fake_extract(monkeypatch):
    async def _noop(session_key):
        return None
    monkeypatch.setattr(app_module, "maybe_auto_extract", _noop)


def _turn_end_statuses(session_key):
    out = []
    for _eid, payload in event_store.since(session_key, None):
        body = payload.strip()
        if not body.startswith("data:"):
            continue
        try:
            frame = json.loads(body[5:].strip())
        except ValueError:
            continue
        if isinstance(frame, dict) and frame.get("type") == "turn_end":
            out.append(frame.get("status"))
    return out


def test_stop_marks_turn_end_aborted():
    key = "test:aborted:stop-marks"

    async def main():
        gate = anyio.Event()

        async def source():
            yield bridge._sse({"delta": "working"})
            await gate.wait()
            yield bridge._sse({"delta": "abort card text"})
            yield bridge._sse("[DONE]")

        task = app_module._start_turn_recorder(key, source)
        await anyio.sleep(0.05)
        chat_turn.mark_stop_requested(key)   # what POST /api/chat/stop does
        gate.set()
        await task

    anyio.run(main)
    assert _turn_end_statuses(key) == ["aborted"]


def test_normal_turn_still_ends_ok():
    key = "test:aborted:control-ok"

    async def main():
        async def source():
            yield bridge._sse({"delta": "hi"})
            yield bridge._sse("[DONE]")

        await app_module._start_turn_recorder(key, source)

    anyio.run(main)
    assert _turn_end_statuses(key) == ["ok"]


def test_stale_stop_does_not_abort_next_turn():
    key = "test:aborted:stale"
    chat_turn.mark_stop_requested(key)       # a stop sent while idle

    async def main():
        async def source():
            yield bridge._sse({"delta": "fresh"})
            yield bridge._sse("[DONE]")

        await app_module._start_turn_recorder(key, source)

    anyio.run(main)
    assert _turn_end_statuses(key) == ["ok"]


def test_flag_cleared_after_turn():
    key = "test:aborted:cleared"

    async def main():
        async def source():
            yield bridge._sse({"delta": "x"})
            yield bridge._sse("[DONE]")

        chat_turn.mark_stop_requested(key)
        task = app_module._start_turn_recorder(key, source)
        await task

    anyio.run(main)
    assert key not in chat_turn._STOP_REQUESTED


def test_stop_route_marks_only_a_live_turn(monkeypatch):
    from fastapi.testclient import TestClient

    key = "test:aborted:route"
    calls = []

    async def fake_gateway_call(method, params, timeout=10):
        calls.append(method)
        return {"runIds": ["r1"]}

    monkeypatch.setattr(bridge, "gateway_call", fake_gateway_call)
    monkeypatch.setattr(app_module.sessions_store, "session_key_for", lambda sid: key)
    chat_turn._STOP_REQUESTED.discard(key)

    client = TestClient(app_module.app)

    # No live turn: the stop is accepted but must not mark anything.
    r = client.post("/api/chat/stop/sess-x")
    assert r.status_code == 200 and r.json()["ok"] is True
    assert key not in chat_turn._STOP_REQUESTED

    # Live turn: the stop marks it.
    class _Live:
        def done(self):
            return False

    app_module._TURN_TASKS[key] = _Live()
    try:
        r = client.post("/api/chat/stop/sess-x")
        assert r.status_code == 200
        assert key in chat_turn._STOP_REQUESTED
    finally:
        app_module._TURN_TASKS.pop(key, None)
        chat_turn._STOP_REQUESTED.discard(key)
    assert calls == ["chat.abort", "chat.abort"]

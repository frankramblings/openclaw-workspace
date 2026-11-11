"""A turn that ends ok/error with no live reader attached marks the session
unread (touch=False). Aborted (user Stop) and watched turns do not."""
import json

import anyio
import pytest

from backend import app as app_module
from backend import bridge, chat_turn, config, event_store, sessions_store


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")

    async def _noop(session_key):
        return None
    monkeypatch.setattr(app_module, "maybe_auto_extract", _noop)


def _mk():
    rec = sessions_store.create(name="t", model=None, endpoint_url=None,
                                endpoint_id=None, speed=None)
    return rec, rec["sessionKey"] if rec.get("sessionKey") else rec["id"]


def _drive(key, source):
    async def main():
        await app_module._start_turn_recorder(key, source)
    anyio.run(main)


async def _ok_source():
    yield bridge._sse({"delta": "hi"})
    yield bridge._sse("[DONE]")


async def _err_source():
    yield bridge._sse({"delta": "hi"})
    raise RuntimeError("boom")


def _types(key):
    out = []
    for _eid, payload in event_store.since(key, None):
        body = payload.strip()
        if "[DONE]" in body:
            out.append("DONE")
            continue
        try:
            out.append(json.loads(body[5:].strip()).get("type", "delta"))
        except ValueError:
            out.append("?")
    return out


def test_subscriber_count():
    key = "test:unread:count"
    assert event_store.subscriber_count(key) == 0
    q1 = event_store.subscribe(key)
    q2 = event_store.subscribe(key)
    assert event_store.subscriber_count(key) == 2
    event_store.unsubscribe(key, q1)
    assert event_store.subscriber_count(key) == 1
    event_store.unsubscribe(key, q2)
    assert event_store.subscriber_count(key) == 0


def test_unwatched_ok_turn_marks_unread_without_touch():
    rec, key = _mk()
    before = sessions_store.get(rec["id"])["updated"]
    _drive(key, _ok_source)
    after = sessions_store.get(rec["id"])
    assert after["unread"] is True
    assert after["updated"] == before


def test_watched_turn_stays_read():
    rec, key = _mk()
    q = event_store.subscribe(key)
    try:
        _drive(key, _ok_source)
    finally:
        event_store.unsubscribe(key, q)
    assert not sessions_store.get(rec["id"]).get("unread")


def test_stopped_turn_stays_read():
    rec, key = _mk()

    async def src():
        yield bridge._sse({"delta": "x"})
        chat_turn.mark_stop_requested(key)
        yield bridge._sse("[DONE]")
    _drive(key, src)
    assert not sessions_store.get(rec["id"]).get("unread")


def test_error_turn_marks_unread():
    rec, key = _mk()
    with pytest.raises(RuntimeError):
        _drive(key, _err_source)
    assert sessions_store.get(rec["id"])["unread"] is True


def test_unknown_session_key_does_not_raise():
    key = "test:unread:no-such-session"
    _drive(key, _ok_source)
    assert _types(key)[-1] == "DONE"


def test_frames_unchanged():
    rec, key = _mk()
    _drive(key, _ok_source)
    types = _types(key)
    assert types[0] == "turn_start"
    assert types[-2:] == ["turn_end", "DONE"]

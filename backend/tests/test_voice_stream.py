"""/api/voice/stream proxy against a loopback fake Deepgram-style upstream."""
import asyncio
import json
import threading

import pytest
import websockets
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend import voice_stream

KEY = "test-parakeet-key"


class FakeUpstream:
    """Runs a websockets server in its own thread/loop and records what arrives."""

    def __init__(self):
        self.audio, self.text, self.headers, self.path = [], [], {}, ""
        self.ready = threading.Event()
        self.loop = None

    async def handler(self, conn):
        self.path = conn.request.path
        self.headers = {k.lower(): v for k, v in conn.request.headers.items()}
        async for msg in conn:
            if isinstance(msg, bytes):
                self.audio.append(msg)
                await conn.send(json.dumps({"type": "Results", "is_final": False,
                                            "channel": {"alternatives": [{"transcript": "hel"}]}}))
            else:
                self.text.append(msg)
                if json.loads(msg).get("type") == "Finalize":
                    await conn.send(json.dumps({"type": "Results", "is_final": True, "from_finalize": True,
                                                "channel": {"alternatives": [{"transcript": "hello"}]}}))

    def start(self):
        async def main():
            self.loop = asyncio.get_running_loop()
            async with websockets.serve(self.handler, "127.0.0.1", 0) as server:
                self.port = server.sockets[0].getsockname()[1]
                self.stop = asyncio.Event()
                self.ready.set()
                await self.stop.wait()
        self.thread = threading.Thread(target=lambda: asyncio.run(main()), daemon=True)
        self.thread.start()
        assert self.ready.wait(5)

    def close(self):
        self.loop.call_soon_threadsafe(self.stop.set)
        self.thread.join(5)


@pytest.fixture
def upstream(tmp_path, monkeypatch):
    fake = FakeUpstream()
    fake.start()
    keyfile = tmp_path / "key"
    keyfile.write_text(KEY + "\n")
    monkeypatch.setenv("OPENCLAW_PARAKEET_KEY_FILE", str(keyfile))
    monkeypatch.setenv("OPENCLAW_VOICE_STREAM_URL", f"ws://127.0.0.1:{fake.port}/v1/listen")
    yield fake
    fake.close()


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(voice_stream.router)
    return TestClient(app)


QUERY = "?encoding=linear16&sample_rate=16000&channels=1&interim_results=true"


def test_audio_up_finalize_up_results_down(client, upstream):
    pcm = b"\x01\x00" * 1600
    with client.websocket_connect("/api/voice/stream" + QUERY) as ws:
        ws.send_bytes(pcm)
        interim = json.loads(ws.receive_text())
        assert interim["type"] == "Results" and interim["channel"]["alternatives"][0]["transcript"] == "hel"
        ws.send_text('{"type":"Finalize"}')
        final = json.loads(ws.receive_text())
        assert final["from_finalize"] is True and final["is_final"] is True
    assert upstream.audio == [pcm]
    assert [json.loads(t)["type"] for t in upstream.text] == ["Finalize"]
    assert upstream.headers["authorization"] == f"Token {KEY}"
    assert "encoding=linear16" in upstream.path and "sample_rate=16000" in upstream.path
    assert "interim_results=true" in upstream.path


def test_bad_frames_are_dropped_not_forwarded(client, upstream):
    with client.websocket_connect("/api/voice/stream") as ws:
        ws.send_text("not json")
        ws.send_text('{"type":"Evil"}')
        ws.send_text('{"type":"KeepAlive"}')
        ws.send_bytes(b"\x00" * 3)  # odd length is not int16 PCM: closes the socket
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_text()
        assert exc.value.code == 1009
    assert upstream.audio == []
    assert [json.loads(t)["type"] for t in upstream.text] == ["KeepAlive"]


def test_unavailable_upstream_closes_cleanly(client, tmp_path, monkeypatch):
    keyfile = tmp_path / "key"
    keyfile.write_text(KEY)
    monkeypatch.setenv("OPENCLAW_PARAKEET_KEY_FILE", str(keyfile))
    monkeypatch.setenv("OPENCLAW_VOICE_STREAM_URL", "ws://127.0.0.1:1/v1/listen")  # nothing listens
    with client.websocket_connect("/api/voice/stream" + QUERY) as ws:
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_text()
        assert exc.value.code == 1013


def test_missing_key_closes_cleanly_without_dialing(client, tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("OPENCLAW_PARAKEET_KEY_FILE", str(tmp_path / "absent"))
    monkeypatch.setenv("OPENCLAW_PARAKEET_SSH_HOST", "")  # no ssh fallback
    monkeypatch.setattr(voice_stream, "_key_cache", {"key": None, "at": 0.0})

    async def no_dial(*a, **k):
        raise AssertionError("must not dial upstream without a key")

    monkeypatch.setattr(voice_stream.websockets, "connect", no_dial)
    with client.websocket_connect("/api/voice/stream") as ws:
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_text()
        assert exc.value.code == 1013
    assert "credential unavailable" in caplog.text
    assert KEY not in caplog.text


def test_default_upstream_follows_local_host(monkeypatch):
    monkeypatch.delenv("OPENCLAW_VOICE_STREAM_URL", raising=False)
    monkeypatch.setenv("WORKSPACE_LOCAL_HOST", "10.1.2.3")
    assert voice_stream._default_url() == "ws://10.1.2.3:9001/v1/listen"

"""Same-origin, credential-hiding websocket proxy for the local box's Deepgram-compatible
live ASR (Parakeet, ws://<local_host>:9001/v1/listen, protocol "deepgram-live-ws").

The browser push-to-talk does NOT use this: it records with MediaRecorder and POSTs the
clip to /api/transcribe (Whisper on <local_host>:9000, no key). Live streaming ASR is
used only by the native app's hold-to-talk. The Parakeet service wants an API key that
lives on the ASR box (~/.config/kamino/parakeet-api-key); this proxy fetches it and
adds it upstream so the key never reaches a phone. The service is reachable on the
tailnet but not without that key, hence the proxy.

Env: OPENCLAW_VOICE_STREAM_URL (upstream ws URL), OPENCLAW_PARAKEET_KEY_FILE (local key
file, preferred), OPENCLAW_PARAKEET_SSH_HOST (ssh alias to read the key from, default
"kamino"; empty disables the ssh fallback).

Auth: the app-wide AuthGateMiddleware already gates websocket handshakes, so this route
needs no check of its own.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import time
from pathlib import Path

import websockets
from fastapi import APIRouter, WebSocket
from starlette.websockets import WebSocketDisconnect

from . import config

router = APIRouter()
log = logging.getLogger(__name__)
_KEY_TTL_S = 3600
_key_cache: dict = {"key": None, "at": 0.0}


def _default_url() -> str:
    return f"ws://{config.local_host()}:9001/v1/listen"


def _api_key() -> str | None:
    """Local key file first (OPENCLAW_PARAKEET_KEY_FILE or ~/.config/kamino/parakeet-api-key),
    else read it over ssh from the ASR box. Cached in memory only, never logged."""
    path = Path(os.environ.get("OPENCLAW_PARAKEET_KEY_FILE", str(Path.home() / ".config/kamino/parakeet-api-key")))
    try:
        if path.is_file():
            return path.read_text().strip() or None
    except OSError:
        return None
    if _key_cache["key"] and time.monotonic() - _key_cache["at"] < _KEY_TTL_S:
        return _key_cache["key"]
    host = os.environ.get("OPENCLAW_PARAKEET_SSH_HOST", "kamino")
    if not host:
        return None
    try:
        proc = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=4", host,
                               "cat", ".config/kamino/parakeet-api-key"],
                              capture_output=True, text=True, timeout=6)
        if proc.returncode == 0 and proc.stdout.strip():
            _key_cache.update(key=proc.stdout.strip(), at=time.monotonic())
            return _key_cache["key"]
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


@router.websocket("/api/voice/stream")
async def voice_stream(client: WebSocket):
    # Accept first so an unavailable backend is a clean websocket close (1013, try again
    # later) rather than an HTTP 403 on the handshake.
    await client.accept()
    key = await asyncio.to_thread(_api_key)
    if not key:
        log.warning("live ASR unavailable: Parakeet credential unavailable")
        await client.close(code=1013)
        return
    base = os.environ.get("OPENCLAW_VOICE_STREAM_URL") or _default_url()
    separator = "&" if "?" in base else "?"
    url = base + separator + "encoding=linear16&sample_rate=16000&channels=1&interim_results=true"
    try:
        upstream = await websockets.connect(url, additional_headers={"Authorization": f"Token {key}"},
                                            open_timeout=6, close_timeout=2, max_size=1024 * 1024)
    except Exception as exc:
        log.warning("live ASR upstream unavailable: %s", type(exc).__name__)
        await client.close(code=1013)
        return

    async def to_upstream():
        while True:
            try:
                frame = await client.receive()
            except WebSocketDisconnect:
                return "disconnect"
            if frame.get("type") == "websocket.disconnect":
                return "disconnect"
            data = frame.get("bytes")
            if data is not None:
                if len(data) > 65536 or len(data) % 2:
                    await client.close(code=1009)
                    return "disconnect"
                await upstream.send(data)
                continue
            message = frame.get("text")
            if message is None or len(message) > 256:
                continue
            try:
                kind = json.loads(message).get("type")
            except (ValueError, AttributeError):
                continue
            if kind in ("Finalize", "KeepAlive", "CloseStream"):
                await upstream.send(json.dumps({"type": kind}))
                if kind == "CloseStream":
                    return "finalize"

    async def to_client():
        async for message in upstream:
            if isinstance(message, str):
                await client.send_text(message)

    down = asyncio.create_task(to_upstream())
    up = asyncio.create_task(to_client())
    try:
        done, _ = await asyncio.wait({down, up}, timeout=600, return_when=asyncio.FIRST_COMPLETED)
        if down in done and not not down.cancelled() and not down.exception() and down.result() == "finalize":
            try:
                await asyncio.wait_for(up, timeout=8)
            except (asyncio.TimeoutError, websockets.ConnectionClosed):
                pass
    except (WebSocketDisconnect, websockets.ConnectionClosed, OSError):
        pass
    finally:
        down.cancel()
        up.cancel()
        await asyncio.gather(down, up, return_exceptions=True)
        await upstream.close()
        try:
            await client.close()
        except RuntimeError:
            pass

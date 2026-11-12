"""Native APNs delivery, separate from browser Web Push.

Config: JSON file (default ~/.config/openclaw/apns/config.json, override with
OPENCLAW_APNS_CONFIG) with key_id, team_id, key_path (.p8) and bundle_id.
Devices are stored in DATA_DIR/push/apns-devices.json, one row per token, each
with its environment (sandbox or production). Delivery shells out to
`curl --http2` with headers and URL fed through `--config -` on stdin so the
provider JWT never appears in the process list.

Test-only overrides: OPENCLAW_APNS_SANDBOX_HOST / OPENCLAW_APNS_PRODUCTION_HOST
replace the Apple hosts, OPENCLAW_APNS_CA_BUNDLE makes curl trust a loopback
server's certificate.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Optional

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from fastapi import APIRouter
from pydantic import BaseModel, field_validator

from . import config, fsutil

router = APIRouter()
log = logging.getLogger(__name__)
_LOCK = threading.Lock()
HOSTS = {"sandbox": "https://api.sandbox.push.apple.com", "production": "https://api.push.apple.com"}
_HOST_ENV = {"sandbox": "OPENCLAW_APNS_SANDBOX_HOST", "production": "OPENCLAW_APNS_PRODUCTION_HOST"}

# Apple rejects provider tokens refreshed more often than every 20 minutes and
# tokens older than 60. Refresh at 45.
JWT_REFRESH_S = 45 * 60
# Permanent per-device rejections: the token will never work again.
_PRUNE_REASONS = {"BadDeviceToken", "DeviceTokenNotForTopic"}
_MAX_PAYLOAD_BYTES = 4096
_SEND_CONCURRENCY = 8
_now = time.time  # monkeypatched in tests


class Device(BaseModel):
    token: str
    environment: str
    bundle_id: Optional[str] = None
    device_name: Optional[str] = None

    @field_validator("token")
    @classmethod
    def valid_token(cls, value: str) -> str:
        value = value.lower()
        if not re.fullmatch(r"(?:[0-9a-f]{2}){32,100}", value):
            raise ValueError("token must be 64 to 200 hex characters")
        return value

    @field_validator("environment")
    @classmethod
    def valid_environment(cls, value: str) -> str:
        if value not in HOSTS:
            raise ValueError("environment must be sandbox or production")
        return value

    @field_validator("bundle_id", "device_name")
    @classmethod
    def short_text(cls, value):
        return value[:100] if isinstance(value, str) else None


class DeviceRemoval(BaseModel):
    token: str
    environment: Optional[str] = None

    @field_validator("token")
    @classmethod
    def valid_token(cls, value: str) -> str:
        return Device.valid_token(value)

    @field_validator("environment")
    @classmethod
    def valid_environment(cls, value):
        return value if value is None else Device.valid_environment(value)


def _store_file() -> Path:
    return config.DATA_DIR / "push" / "apns-devices.json"


def _load() -> list[dict]:
    return list(fsutil.load_json_guarded(_store_file(), {"devices": []}, logger=log).get("devices", []))


def devices() -> list[dict]:
    with _LOCK:
        return _load()


def _save(items: list[dict]) -> None:
    path = _store_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    fsutil.atomic_write_json(path, {"devices": items})
    path.chmod(0o600)


def add_device(token: str, environment: str, bundle_id: str | None = None,
               device_name: str | None = None) -> None:
    """Register a token. One row per token: re-registering under a different
    environment replaces the old row, so a token never lingers under both."""
    row = Device(token=token, environment=environment, bundle_id=bundle_id,
                 device_name=device_name).model_dump(exclude_none=True)
    row["updated"] = int(_now())
    with _LOCK:
        items = [i for i in _load() if i.get("token") != row["token"]]
        items.append(row)
        _save(items)


def remove_device(token: str, environment: str | None = None) -> bool:
    """Remove a token. When `environment` is given it must match the stored row,
    so a late DELETE for an old environment cannot drop a fresh registration."""
    token = Device.valid_token(token)
    with _LOCK:
        items = _load()
        keep = [i for i in items if not (i.get("token") == token
                and (environment is None or i.get("environment") == environment))]
        if len(keep) != len(items):
            _save(keep)
        return len(keep) != len(items)


def _config() -> tuple[dict | None, str | None]:
    path = Path(os.environ.get("OPENCLAW_APNS_CONFIG", str(Path.home() / ".config/openclaw/apns/config.json")))
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None, f"config file missing or invalid ({path})"
    if not isinstance(data, dict) or not all(isinstance(data.get(k), str) and data[k]
                                              for k in ("key_id", "team_id", "key_path", "bundle_id")):
        return None, "incomplete config (need key_id, team_id, key_path, bundle_id)"
    try:
        data = {**data, "_mtime": Path(data["key_path"]).stat().st_mtime_ns}
    except OSError:
        return None, "key file missing"
    return data, None


@router.get("/api/push/devices/status")
@router.get("/api/push/apns/status")
def status():
    cfg, reason = _config()
    result = {"configured": cfg is not None, "devices": len(devices())}
    if reason:
        result["reason"] = reason
        log.warning("APNs not configured: %s", reason)
    return result


def log_startup_status() -> None:
    cfg, reason = _config()
    if cfg:
        log.info("APNs configured (key_id=%s, bundle=%s)", cfg["key_id"], cfg["bundle_id"])
    else:
        log.warning("APNs not configured: %s (native push disabled)", reason)


@router.post("/api/push/devices")
@router.post("/api/push/apns/device")
def register(device: Device):
    add_device(device.token, device.environment, device.bundle_id, device.device_name)
    return {"ok": True}


@router.delete("/api/push/devices")
@router.delete("/api/push/apns/device")
def unregister(device: DeviceRemoval):
    return {"ok": True, "removed": remove_device(device.token, device.environment)}


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _sign_jwt(cfg: dict, iat: int) -> str:
    key = serialization.load_pem_private_key(Path(cfg["key_path"]).read_bytes(), password=None)
    head = _b64(json.dumps({"alg": "ES256", "kid": cfg["key_id"]}, separators=(",", ":")).encode())
    body = _b64(json.dumps({"iss": cfg["team_id"], "iat": iat}, separators=(",", ":")).encode())
    signed = f"{head}.{body}"
    r, s = decode_dss_signature(key.sign(signed.encode(), ec.ECDSA(hashes.SHA256())))
    return f"{signed}.{_b64(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"


_jwt_cache: dict = {"id": None, "at": 0.0, "token": None}


def _jwt(cfg: dict) -> str:
    """Provider token, cached and refreshed every JWT_REFRESH_S. Invalidated when
    the key id, team id, key path or key file mtime changes."""
    ident = (cfg["key_id"], cfg["team_id"], cfg["key_path"], cfg.get("_mtime"))
    with _LOCK:
        now = _now()
        if (_jwt_cache["token"] and _jwt_cache["id"] == ident
                and 0 <= now - _jwt_cache["at"] < JWT_REFRESH_S):
            return _jwt_cache["token"]
        token = _sign_jwt(cfg, int(now))
        _jwt_cache.update(id=ident, at=now, token=token)
        return token


def _invalidate_jwt() -> None:
    with _LOCK:
        _jwt_cache.update(id=None, token=None)


_SAFE_ID = re.compile(r"[A-Za-z0-9._:-]+")


def _payload_id(payload: dict, field: str, tag_prefix: str = "") -> str:
    value = payload.get(field)
    if not value and tag_prefix and str(payload.get("tag") or "").startswith(tag_prefix):
        value = str(payload["tag"])[len(tag_prefix):]
    return str(value or "")


def _kind(payload: dict) -> str:
    return str(payload.get("kind") or "")


def collapse_id(payload: dict) -> str:
    """apns-collapse-id, at most 64 bytes. Readable when it fits:
    turn-<session_id>, approval-<approval_id>, task-<task_id>, approval-batch.
    Ids that are too long or not header-safe fall back to <kind>-<sha256[:40]>."""
    kind = _kind(payload)
    if kind == "approval":
        ident = _payload_id(payload, "approval_id", "approval-")
        ident = "" if ident == "batch" else ident
        name = "approval"
        if not ident:
            return "approval-batch"
    elif kind == "task":
        name, ident = "task", _payload_id(payload, "task_id", "task-")
    elif kind == "turn":
        name, ident = "turn", _payload_id(payload, "session_id")
    else:
        name = (re.sub(r"[^A-Za-z0-9]", "", kind) or "gary")[:12]
        ident = str(payload.get("session_id") or payload.get("tag") or "")
    ident = ident or "gary"
    plain = f"{name}-{ident}"
    if _SAFE_ID.fullmatch(plain) and len(plain) <= 64:
        return plain
    return f"{name}-" + hashlib.sha256(ident.encode()).hexdigest()[:40]


_CATEGORIES = {"turn": "GARY_TURN", "task": "GARY_TASK"}
_ROUTING_KEYS = ("kind", "session_id", "approval_id", "task_id", "url", "tag")


def notification(payload: dict) -> dict:
    """APNs JSON body: `aps` plus the Gary routing keys the app needs on tap
    (kind, session_id, approval_id, task_id, url, tag). Empty values are dropped."""
    kind = _kind(payload)
    aps: dict = {"alert": {"title": str(payload.get("title") or "Gary")[:100],
                             "body": str(payload.get("body") or "")[:300]}, "sound": "default"}
    badge = payload.get("badge")
    if isinstance(badge, int) and not isinstance(badge, bool) and badge >= 0:
        aps["badge"] = badge
    if payload.get("session_id"):
        aps["thread-id"] = str(payload["session_id"])[:100]
    if kind == "approval":
        if payload.get("approval_id"):
            aps["category"] = "GARY_APPROVAL"
    elif kind in _CATEGORIES:
        aps["category"] = _CATEGORIES[kind]
    body = {"aps": aps}
    for key in _ROUTING_KEYS:
        if payload.get(key):
            body[key] = payload[key]
    if kind == "task" and "task_id" not in body:
        tid = _payload_id(payload, "task_id", "task-")
        if tid:
            body["task_id"] = tid
    while len(json.dumps(body).encode()) > _MAX_PAYLOAD_BYTES and aps["alert"]["body"]:
        aps["alert"]["body"] = aps["alert"]["body"][: len(aps["alert"]["body"]) // 2]
    return body


def _host(environment: str) -> str:
    return (os.environ.get(_HOST_ENV[environment]) or HOSTS[environment]).rstrip("/")


def _cq(value: str) -> str:
    """Quote a curl config value."""
    if "\n" in value or "\r" in value or "\0" in value:
        raise ValueError("unsafe config value")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


async def _post(url: str, headers: dict, payload: dict) -> tuple[int, dict]:
    """POST over HTTP/2. URL and headers (including the bearer JWT) go through
    `curl --config -` on stdin, never argv. Returns (status, parsed JSON body)."""
    with tempfile.TemporaryDirectory(prefix="apns-") as tmp:
        body_path, out_path = Path(tmp) / "body.json", Path(tmp) / "response"
        body_path.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        lines = ["silent", "show-error", "http2", "max-time = 15", 'request = "POST"',
                 f"url = {_cq(url)}", f"data-binary = {_cq('@' + str(body_path))}",
                 f"output = {_cq(str(out_path))}", 'write-out = "%{http_code} %{http_version}"',
                 'header = "content-type: application/json"']
        ca = os.environ.get("OPENCLAW_APNS_CA_BUNDLE")
        if ca:
            lines.append(f"cacert = {_cq(ca)}")
        lines += [f"header = {_cq(f'{k}: {v}')}" for k, v in headers.items()]
        proc = await asyncio.create_subprocess_exec(
            "curl", "--config", "-", stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, _ = await asyncio.wait_for(proc.communicate("\n".join(lines).encode()), timeout=18)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise RuntimeError("APNs transport timed out")
        if proc.returncode:
            raise RuntimeError(f"APNs transport failed (curl exit {proc.returncode})")
        code, _, version = out.decode().strip().partition(" ")
        if version and version != "2":
            log.warning("APNs connection negotiated HTTP/%s, expected 2", version)
        try:
            data = json.loads(out_path.read_text(encoding="utf-8") or "{}")
        except (OSError, ValueError):
            data = {}
        return int(code), data if isinstance(data, dict) else {}


def _short(token: str) -> str:
    return token[:6] + "..."


def _is_permanent(status_code: int, reason: str) -> bool:
    return status_code == 410 or (status_code in (400, 403) and reason in _PRUNE_REASONS)


async def _send_one(item: dict, jwt: str, cfg: dict, payload: dict, body: dict, sem) -> str:
    """Returns "sent", "stale" or "failed"."""
    headers = {"authorization": f"bearer {jwt}", "apns-topic": cfg["bundle_id"],
               "apns-push-type": "alert", "apns-priority": "10",
               "apns-collapse-id": collapse_id(payload)}
    url = f"{_host(item['environment'])}/3/device/{item['token']}"
    try:
        async with sem:
            status_code, data = await _post(url, headers, body)
    except Exception as exc:
        log.warning("APNs delivery to %s failed: %s %s", _short(item["token"]), type(exc).__name__, exc)
        return "failed"
    reason = str(data.get("reason") or "")
    if status_code == 200:
        return "sent"
    if _is_permanent(status_code, reason):
        log.info("APNs pruning %s (%s %s)", _short(item["token"]), status_code, reason)
        return "stale"
    if status_code == 403 and reason in ("ExpiredProviderToken", "InvalidProviderToken"):
        _invalidate_jwt()
    log.warning("APNs rejected %s: status=%s reason=%s", _short(item["token"]), status_code, reason or "-")
    return "failed"


async def send(payload: dict) -> dict:
    items = devices()
    if not items:
        return {"sent": 0, "reason": "no devices"}
    cfg, reason = _config()
    if cfg is None:
        log.warning("APNs not configured: %s", reason)
        return {"sent": 0, "reason": reason}
    try:
        jwt = await asyncio.to_thread(_jwt, cfg)
    except Exception as exc:
        log.warning("APNs not configured: key could not be loaded (%s)", type(exc).__name__)
        return {"sent": 0, "reason": "key could not be loaded"}
    body, sem = notification(payload), asyncio.Semaphore(_SEND_CONCURRENCY)
    results = await asyncio.gather(*(_send_one(i, jwt, cfg, payload, body, sem) for i in items))
    for item, outcome in zip(items, results):
        if outcome == "stale":
            remove_device(item["token"], item["environment"])
    return {"sent": results.count("sent"), "pruned": results.count("stale")}

"""Native push tests use generated keys and a loopback HTTP/2 Apple stand-in."""
import asyncio
import base64
import datetime
import ipaddress
import json
import os
import re
import subprocess
import time

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.x509.oid import NameOID
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import apns, config


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def credentials(tmp_path, monkeypatch):
    private = ec.generate_private_key(ec.SECP256R1())
    key_path = tmp_path / "test.p8"
    key_path.write_bytes(private.private_bytes(serialization.Encoding.PEM,
                         serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    key_path.chmod(0o600)
    cfg = tmp_path / "apns.json"
    cfg.write_text(json.dumps({"key_id": "TESTKEY123", "team_id": "TESTTEAM12",
                              "key_path": str(key_path), "bundle_id": "com.GaryWorkspace.app"}))
    monkeypatch.setenv("OPENCLAW_APNS_CONFIG", str(cfg))
    return private, key_path, cfg


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(apns.router)
    return TestClient(app)


def test_registration_replaces_environment_and_is_durable(client, credentials):
    token = "ab" * 32
    for environment in ("sandbox", "sandbox", "production"):
        response = client.post("/api/push/apns/device", json={"token": token.upper(), "environment": environment,
                                                               "bundle_id": "com.GaryWorkspace.app",
                                                               "device_name": "Frank's iPhone", "extra": 1})
        assert response.status_code == 200
        assert response.json()["ok"] is True
    path = config.DATA_DIR / "push" / "apns-devices.json"
    rows = json.loads(path.read_text())["devices"]
    assert len(rows) == 1 and rows[0]["environment"] == "production" and rows[0]["token"] == token
    assert rows[0]["device_name"] == "Frank's iPhone"
    assert path.stat().st_mode & 0o777 == 0o600
    assert client.get("/api/push/apns/status").json()["devices"] == 1
    # a late DELETE for the old environment must not drop the fresh registration
    r = client.request("DELETE", "/api/push/apns/device", json={"token": token, "environment": "sandbox"})
    assert r.status_code == 200 and r.json()["removed"] is False
    assert len(apns.devices()) == 1
    r = client.request("DELETE", "/api/push/apns/device", json={"token": token, "environment": "production"})
    assert r.json() == {"ok": True, "removed": True}
    assert apns.devices() == []


def test_registration_survives_reload(client, credentials):
    client.post("/api/push/apns/device", json={"token": "cd" * 32, "environment": "sandbox"})
    fresh = TestClient(_app())  # new app instance, same data dir
    assert fresh.get("/api/push/apns/status").json()["devices"] == 1
    assert apns.devices()[0]["token"] == "cd" * 32


def _app():
    app = FastAPI()
    app.include_router(apns.router)
    return app


@pytest.mark.parametrize("body", [{}, {"token": "abc", "environment": "sandbox"},
    {"token": "zz" * 32, "environment": "sandbox"}, {"token": "ab" * 32},
    {"token": "ab" * 32, "environment": "development"},
    {"token": 123, "environment": "production"}, {"token": "ab" * 300, "environment": "sandbox"}])
def test_registration_rejects_invalid_device(client, body):
    assert client.post("/api/push/apns/device", json=body).status_code == 422
    assert apns.devices() == []


def test_delete_rejects_invalid_token(client):
    assert client.request("DELETE", "/api/push/apns/device", json={"token": "nope"}).status_code == 422


def test_status_checks_presence_without_reading_key(client, credentials, monkeypatch, caplog):
    _, key_path, _ = credentials
    from pathlib import Path
    original = Path.read_bytes

    def guarded(path):
        assert path != key_path, "status must never open the private key"
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", guarded)
    assert client.get("/api/push/apns/status").json() == {"configured": True, "devices": 0}
    key_path.unlink()
    status = client.get("/api/push/apns/status").json()
    assert status["configured"] is False
    assert "key" in status["reason"]
    assert "APNs not configured" in caplog.text


def test_status_without_config_file(client, tmp_path, monkeypatch):
    monkeypatch.setenv("OPENCLAW_APNS_CONFIG", str(tmp_path / "absent.json"))
    status = client.get("/api/push/apns/status").json()
    assert status["configured"] is False and "config file missing" in status["reason"]


@pytest.mark.anyio
async def test_missing_key_degrades_without_transport(credentials, monkeypatch, caplog):
    credentials[1].unlink()
    apns.add_device("ab" * 32, "sandbox")

    async def transport(*a, **k):
        raise AssertionError("no transport call without a key")

    monkeypatch.setattr(apns, "_post", transport)
    result = await apns.send({"title": "Hello"})
    assert result["sent"] == 0
    assert "key" in result["reason"]
    assert "APNs not configured" in caplog.text


@pytest.fixture
def h2_server(tmp_path, monkeypatch):
    """Node's standard library supplies a real TLS HTTP/2-only server (no h1
    fallback), so a passing request proves curl spoke HTTP/2. The fixture fails
    loudly, never skips, when node is missing. The sandbox env maps to
    127.0.0.1 and production to localhost so per-token host choice is visible
    in the :authority header. The first byte pair of the token picks the reply:
    aa 410 Unregistered, bb 400 BadDeviceToken, cc 400 PayloadEmpty,
    dd 403 DeviceTokenNotForTopic, ee 403 ExpiredProviderToken, ff 429, else 200."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.timezone.utc)
    certificate = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
        .public_key(key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=1))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
                                                    x509.DNSName("localhost")]), False)
        .sign(key, hashes.SHA256()))
    cert_path, key_path = tmp_path / "loopback.crt", tmp_path / "loopback.key"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                         serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    script = """
const http2 = require('node:http2');
const fs = require('node:fs');
const server = http2.createSecureServer({cert: fs.readFileSync(process.argv[1]), key: fs.readFileSync(process.argv[2])});
server.on('stream', (stream, headers) => {
  let body = '';
  stream.on('data', chunk => body += chunk);
  stream.on('end', () => {
    console.log(JSON.stringify({headers, body: JSON.parse(body), alpn: stream.session.alpnProtocol}));
    const token = headers[':path'].split('/').pop();
    const plan = {aa: [410, 'Unregistered'], bb: [400, 'BadDeviceToken'], cc: [400, 'PayloadEmpty'],
                  dd: [403, 'DeviceTokenNotForTopic'], ee: [403, 'ExpiredProviderToken'], ff: [429, 'TooManyRequests']}[token.slice(0, 2)];
    if (!plan) { stream.respond({':status': 200}); stream.end(); return; }
    stream.respond({':status': plan[0], 'content-type': 'application/json'});
    stream.end(JSON.stringify({reason: plan[1]}));
  });
});
server.listen(0, '127.0.0.1', () => console.log(server.address().port));
"""
    process = subprocess.Popen(["node", "-e", script, str(cert_path), str(key_path)],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        port = int(process.stdout.readline().strip())
        monkeypatch.setenv("OPENCLAW_APNS_CA_BUNDLE", str(cert_path))
        monkeypatch.setenv("OPENCLAW_APNS_SANDBOX_HOST", f"https://127.0.0.1:{port}")
        monkeypatch.setenv("OPENCLAW_APNS_PRODUCTION_HOST", f"https://localhost:{port}")
        yield f"https://127.0.0.1:{port}", process
    finally:
        process.terminate()
        process.communicate(timeout=5)


@pytest.mark.anyio
async def test_real_http2_request_and_es256_signature(credentials, h2_server, monkeypatch):
    endpoint, process = h2_server
    token = "ab" * 32
    apns.add_device(token, "sandbox")
    payload = {"title": 'Quote "here"', "body": "Reply ready", "kind": "turn", "session_id": "thread-1",
               "tag": "session-thread-1", "url": "/#chat/thread-1", "badge": 3}
    result = await apns.send(payload)
    assert result == {"sent": 1, "pruned": 0}
    request = json.loads(process.stdout.readline())
    headers, body = request["headers"], request["body"]
    assert request["alpn"] == "h2"
    assert headers[":method"] == "POST"
    assert headers[":path"] == "/3/device/" + token
    assert headers[":authority"].startswith("127.0.0.1:")
    assert headers["apns-topic"] == "com.GaryWorkspace.app"
    assert headers["apns-push-type"] == "alert"
    assert headers["apns-priority"] == "10"
    assert headers["apns-collapse-id"] == "turn-thread-1"
    assert headers["content-type"] == "application/json"
    assert body == apns.notification(payload)
    assert body["aps"] == {"alert": {"title": 'Quote "here"', "body": "Reply ready"}, "sound": "default",
                           "badge": 3, "thread-id": "thread-1", "category": "GARY_TURN"}
    assert body["kind"] == "turn" and body["session_id"] == "thread-1" and body["url"] == "/#chat/thread-1"
    jwt = headers["authorization"].removeprefix("bearer ")
    head, claims, signature = jwt.split(".")
    decode = lambda value: base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    assert json.loads(decode(head)) == {"alg": "ES256", "kid": "TESTKEY123"}
    claims_json = json.loads(decode(claims))
    assert set(claims_json) == {"iss", "iat"} and claims_json["iss"] == "TESTTEAM12"
    assert abs(time.time() - claims_json["iat"]) < 10
    raw = decode(signature)
    assert len(raw) == 64
    der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    credentials[0].public_key().verify(der, f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256()))


@pytest.mark.anyio
async def test_host_chosen_per_token_environment(credentials, h2_server):
    _, process = h2_server
    apns.add_device("11" * 32, "sandbox")
    apns.add_device("22" * 32, "production")
    assert await apns.send({"title": "x"}) == {"sent": 2, "pruned": 0}
    seen = {}
    for _ in range(2):
        h = json.loads(process.stdout.readline())["headers"]
        seen[h[":path"].split("/")[-1]] = h[":authority"].split(":")[0]
    assert seen == {"11" * 32: "127.0.0.1", "22" * 32: "localhost"}


def test_default_hosts_are_apples(monkeypatch):
    monkeypatch.delenv("OPENCLAW_APNS_SANDBOX_HOST", raising=False)
    monkeypatch.delenv("OPENCLAW_APNS_PRODUCTION_HOST", raising=False)
    assert apns._host("sandbox") == "https://api.sandbox.push.apple.com"
    assert apns._host("production") == "https://api.push.apple.com"


@pytest.mark.anyio
async def test_pruning_rules_against_real_responses(credentials, h2_server, caplog):
    tokens = {"aa": True, "bb": True, "dd": True,       # Unregistered, BadDeviceToken, NotForTopic
              "cc": False, "ee": False, "ff": False, "11": False}  # PayloadEmpty, Expired JWT, 429, ok
    for prefix in tokens:
        apns.add_device(prefix * 32, "sandbox")
    result = await apns.send({"title": "x"})
    assert result == {"sent": 1, "pruned": 3}
    left = {d["token"][:2] for d in apns.devices()}
    assert left == {p for p, pruned in tokens.items() if not pruned}
    assert "reason=PayloadEmpty" in caplog.text and "status=429" in caplog.text
    assert ("aa" * 32) not in caplog.text and "bearer" not in caplog.text.lower()


@pytest.mark.anyio
async def test_expired_provider_token_drops_cached_jwt(credentials, h2_server, monkeypatch):
    _, process = h2_server
    apns.add_device("ee" * 32, "sandbox")
    clock = [1_800_000_000.0]
    monkeypatch.setattr(apns, "_now", lambda: clock[0])
    await apns.send({"title": "x"})
    clock[0] += 5
    await apns.send({"title": "x"})
    auth = [json.loads(process.stdout.readline())["headers"]["authorization"] for _ in range(2)]
    assert auth[0] != auth[1]  # rejected token was re-minted


@pytest.mark.anyio
async def test_jwt_cached_then_refreshed_and_invalidated_on_config_change(credentials, h2_server, monkeypatch):
    _, process = h2_server
    apns.add_device("ab" * 32, "sandbox")
    clock = [1_800_000_000.0]
    monkeypatch.setattr(apns, "_now", lambda: clock[0])

    async def auth_of_next_send():
        await apns.send({"title": "x"})
        return json.loads(process.stdout.readline())["headers"]["authorization"]

    first = await auth_of_next_send()
    clock[0] += 30 * 60
    assert await auth_of_next_send() == first            # still cached at 30 min
    clock[0] += 16 * 60
    refreshed = await auth_of_next_send()                 # 46 min: refreshed
    assert refreshed != first
    assert await auth_of_next_send() == refreshed
    cfg = json.loads(credentials[2].read_text())
    cfg["key_id"] = "OTHERKEY99"
    credentials[2].write_text(json.dumps(cfg))
    changed = await auth_of_next_send()                   # key id change: new token at once
    assert changed != refreshed
    head = changed.removeprefix("bearer ").split(".")[0]
    assert json.loads(base64.urlsafe_b64decode(head + "==="))["kid"] == "OTHERKEY99"
    os.utime(credentials[1], ns=(1, 1))                   # key file mtime change
    assert await auth_of_next_send() != changed


@pytest.mark.anyio
async def test_jwt_not_in_process_arguments(credentials, h2_server, monkeypatch):
    seen = []
    real = asyncio.create_subprocess_exec

    async def spy(*args, **kw):
        seen.append(args)
        return await real(*args, **kw)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    apns.add_device("ab" * 32, "sandbox")
    assert (await apns.send({"title": "x"}))["sent"] == 1
    flat = " ".join(seen[0])
    assert "bearer" not in flat.lower() and "/3/device" not in flat and seen[0][:3] == ("curl", "--config", "-")


@pytest.mark.anyio
async def test_devices_are_sent_concurrently(credentials, monkeypatch):
    for n in range(4):
        apns.add_device(f"{n:02x}" * 32, "sandbox")

    async def slow_transport(url, headers, payload):
        await asyncio.sleep(0.3)
        return 200, {}

    monkeypatch.setattr(apns, "_post", slow_transport)
    started = time.monotonic()
    assert (await apns.send({"title": "x"}))["sent"] == 4
    assert time.monotonic() - started < 0.9


@pytest.mark.anyio
async def test_transport_failure_keeps_device(credentials, monkeypatch):
    apns.add_device("ab" * 32, "sandbox")

    async def boom(*a, **k):
        raise RuntimeError("APNs transport failed")

    monkeypatch.setattr(apns, "_post", boom)
    assert await apns.send({"title": "x"}) == {"sent": 0, "pruned": 0}
    assert len(apns.devices()) == 1


def test_payload_contract_per_kind():
    turn = apns.notification({"title": "Chat", "body": "done", "kind": "turn", "session_id": "s1",
                              "tag": "session-s1", "badge": 0, "url": "/#chat/s1"})
    assert turn["aps"]["category"] == "GARY_TURN" and turn["aps"]["thread-id"] == "s1" and turn["aps"]["badge"] == 0
    assert (turn["kind"], turn["session_id"], turn["url"]) == ("turn", "s1", "/#chat/s1")
    task = apns.notification({"title": "Finished", "body": "x finished.", "kind": "task", "session_id": "",
                              "task_id": "job:1", "tag": "task-job:1", "badge": 2})
    assert task["aps"]["category"] == "GARY_TASK" and "thread-id" not in task["aps"]
    assert task["task_id"] == "job:1" and "session_id" not in task
    legacy = apns.notification({"kind": "task", "tag": "task-job:9"})
    assert legacy["task_id"] == "job:9"
    single = apns.notification({"kind": "approval", "approval_id": "p123", "title": "Review", "badge": 2,
                                "url": "/#approvals"})
    assert single["aps"]["category"] == "GARY_APPROVAL" and single["approval_id"] == "p123"
    assert "category" not in apns.notification({"kind": "approval"})["aps"]
    assert "category" not in apns.notification({"title": "x"})["aps"]


def test_payload_fits_apns_limit():
    body = apns.notification({"title": "t" * 500, "body": "b" * 5000, "kind": "turn", "url": "u" * 3600})
    assert len(json.dumps(body).encode()) <= 4096


def test_collapse_ids():
    cid = apns.collapse_id
    assert cid({"kind": "turn", "session_id": "abc"}) == "turn-abc"
    assert cid({"kind": "approval", "approval_id": "p1"}) == "approval-p1"
    assert cid({"kind": "approval", "tag": "approval-batch"}) == "approval-batch"
    assert cid({"kind": "task", "task_id": "job:1"}) == "task-job:1"
    assert cid({"kind": "task", "tag": "task-job:2"}) == "task-job:2"
    assert cid({"kind": "turn", "session_id": "abc", "body": "changed"}) == "turn-abc"
    long = cid({"kind": "turn", "session_id": "x" * 200})
    assert len(long.encode()) <= 64 and long.startswith("turn-")
    assert long == cid({"kind": "turn", "session_id": "x" * 200, "body": "z"})
    assert long != cid({"kind": "turn", "session_id": "y" * 200})
    assert len(cid({"kind": "task", "task_id": "with space/\u00e9"}).encode()) <= 64
    assert re.fullmatch(r"[A-Za-z0-9._:-]+", cid({"kind": "task", "task_id": "with space/\u00e9"}))
    assert cid({"title": "x"}) == "gary-gary"


@pytest.mark.anyio
async def test_apns_is_independent_of_web_push_support(monkeypatch):
    from backend import push
    calls = []

    async def native(payload):
        calls.append(payload)
        return {"sent": 1, "pruned": 0}

    monkeypatch.setattr(apns, "send", native)
    monkeypatch.setattr(push, "supported", lambda: False)
    result = await push.send({"kind": "task", "title": "Finished"})
    assert calls[0]["kind"] == "task"
    assert result == {"sent": 0, "reason": "push not supported"}


@pytest.mark.anyio
async def test_native_failure_and_slowness_do_not_break_or_serialize_web(monkeypatch):
    from backend import push
    web_done = []

    async def native(payload):
        await asyncio.sleep(0.3)
        raise RuntimeError("apns down")

    async def web(payload):
        web_done.append(time.monotonic())
        return {"sent": 1, "pruned": 0}

    monkeypatch.setattr(apns, "send", native)
    monkeypatch.setattr(push, "_send_web", web)
    started = time.monotonic()
    assert await push.send({"title": "x"}) == {"sent": 1, "pruned": 0}
    assert web_done[0] - started < 0.1  # web did not wait for the native attempt


@pytest.mark.anyio
async def test_web_failure_does_not_stop_native(monkeypatch):
    from backend import push
    calls = []

    async def native(payload):
        calls.append(payload)

    monkeypatch.setattr(apns, "send", native)
    monkeypatch.setattr(push, "supported", lambda: True)
    monkeypatch.setattr(push, "_subscriptions_file", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    result = await push.send({"title": "x"})
    assert calls and result["sent"] == 0


# ---- hooks: each web push call site reaches apns.send with web push unsupported ----

@pytest.fixture
def native_calls(monkeypatch):
    from backend import push
    calls = []

    async def native(payload):
        calls.append(payload)
        return {"sent": 1, "pruned": 0}

    monkeypatch.setattr(apns, "send", native)
    monkeypatch.setattr(push, "supported", lambda: False)
    return calls


@pytest.mark.anyio
async def test_approval_hook_reaches_apns(native_calls):
    from backend import approvals
    approvals.reset_for_tests()
    rec = approvals.create(approvals.validate_proposal(
        {"title": "Run deploy", "summary": "Deploy to prod\nmore", "source": "test"}))
    await approvals.notify_new(rec)
    payload = native_calls[0]
    assert payload["kind"] == "approval" and payload["approval_id"] == rec["id"] and payload["url"] == "/#approvals"
    body = apns.notification(payload)
    assert body["aps"]["category"] == "GARY_APPROVAL" and apns.collapse_id(payload) == f"approval-{rec['id']}"


@pytest.mark.anyio
async def test_approval_batch_hook_has_no_actions(native_calls, monkeypatch):
    from backend import approvals
    approvals.reset_for_tests()
    monkeypatch.setattr(approvals, "pending_count", lambda: 3)
    approvals._debounce.last_sent_ms = approvals._now_ms()
    approvals._debounce.deferred = 2
    approvals._debounce.window_ms = 0
    await approvals._flush_later(0)
    payload = native_calls[0]
    assert "approval_id" not in payload
    assert "category" not in apns.notification(payload)["aps"]
    assert apns.collapse_id(payload) == "approval-batch"


@pytest.mark.anyio
async def test_task_hook_reaches_apns(native_calls):
    from backend import task_push
    task_push.reset_for_tests()
    rec = {"id": "job:7", "state": "done", "label": "Render", "kind": "render", "session_key": "sk",
           "session_id": "sid", "error": "", "created": 1_000_000, "updated": 1_000_000 + 90_000}
    assert task_push.on_terminal(rec) is True
    assert await task_push.drain() == 1
    payload = native_calls[0]
    assert (payload["kind"], payload["task_id"], payload["session_id"]) == ("task", "job:7", "sid")
    body = apns.notification(payload)
    assert body["aps"]["category"] == "GARY_TASK" and body["aps"]["alert"]["title"] == "Finished"
    assert apns.collapse_id(payload) == "task-job:7"


@pytest.mark.anyio
async def test_turn_completion_hook_reaches_apns(native_calls, monkeypatch):
    from backend import app as app_module, chat_turn, sessions_store
    monkeypatch.setattr(sessions_store, "id_for_session_key", lambda k: "sid-1")
    monkeypatch.setattr(sessions_store, "get", lambda i: {"name": "Plan the trip"})
    spawned = []
    monkeypatch.setattr(app_module, "_spawn", lambda coro: spawned.append(coro))
    chat_turn._notify_turn_completion("agent:main:x", "All done here")
    assert len(spawned) == 1
    await spawned[0]
    payload = native_calls[0]
    assert (payload["kind"], payload["session_id"], payload["title"]) == ("turn", "sid-1", "Plan the trip")
    assert payload["url"] == "/#chat/sid-1"  # added by push.with_thread_url when the session resolves
    assert apns.collapse_id(payload) == "turn-sid-1"

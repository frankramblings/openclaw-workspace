"""Approval Inbox: store, routes, handlers, expiry, idempotency, size limits,
crash-safe store, and push debounce (sender mocked)."""
from __future__ import annotations

import asyncio
import json
from unittest import mock

import pytest
from fastapi.testclient import TestClient

from backend import app as app_module
from backend import approvals, config, push


@pytest.fixture(autouse=True)
def _quiet_push(monkeypatch):
    """No real web push in tests; record payloads instead."""
    sent = []

    async def fake_send(payload):
        sent.append(payload)
        return {"sent": 1}

    monkeypatch.setattr(push, "send", fake_send)
    monkeypatch.setattr(push, "unseen_count", lambda: 0)
    approvals.reset_for_tests()
    yield sent
    approvals.reset_for_tests()


@pytest.fixture
def client():
    return TestClient(app_module.app)


def _body(**over):
    base = {"title": "Send Marissa the dinner text", "summary": "Text Marissa: running 20 late.\nSecond line.",
            "kind": "message_send", "risk": "low", "source": "test",
            "draft": {"text": "Running 20 late, start without me.", "to": "+16175550100"}}
    base.update(over)
    return base


# ---- create / list / get ----------------------------------------------------

def test_create_lists_pending_newest_first(client):
    a = client.post("/api/approvals", json=_body(title="first")).json()
    b = client.post("/api/approvals", json=_body(title="second")).json()
    assert a["status"] == "pending" and len(a["id"]) == 10
    r = client.get("/api/approvals").json()
    assert [p["title"] for p in r["items"]] == ["second", "first"]
    assert client.get("/api/approvals/count").json() == {"pending": 2}
    one = client.get(f"/api/approvals/{b['id']}").json()
    assert one["kind"] == "message_send" and one["draft"]["to"] == "+16175550100"
    assert one["expires_ms"] - one["created_ms"] == 72 * 3600 * 1000
    assert client.get("/api/approvals/nope").status_code == 404


def test_store_file_lives_under_data_dir(client):
    client.post("/api/approvals", json=_body())
    path = config.DATA_DIR / "approvals" / "store.json"
    assert path.exists()
    data = json.loads(path.read_text())
    assert data["schema_version"] == 1 and len(data["proposals"]) == 1


def test_validation_400s(client):
    assert client.post("/api/approvals", json={"summary": "x"}).status_code == 400
    assert client.post("/api/approvals", json=_body(kind="nuke")).status_code == 400
    assert client.post("/api/approvals", json=_body(risk="yolo")).status_code == 400
    assert client.post("/api/approvals", json=_body(expires_hours=0)).status_code == 400
    assert client.post("/api/approvals", json=_body(draft="not an object")).status_code == 400
    r = client.get("/api/approvals?status=weird")
    assert r.status_code == 400


def test_size_limits(client):
    assert client.post("/api/approvals", json=_body(title="t" * 201)).status_code == 400
    assert client.post("/api/approvals", json=_body(summary="s" * 2001)).status_code == 400
    assert client.post("/api/approvals", json=_body(draft={"text": "d" * 20001})).status_code == 400
    ok = client.post("/api/approvals", json=_body(title="t" * 200, summary="s" * 2000,
                                                  draft={"text": "d" * 20000}))
    assert ok.status_code == 200


def test_unknown_handler_400(client):
    r = client.post("/api/approvals", json=_body(handler="shell_exec"))
    assert r.status_code == 400 and "unknown handler" in r.json()["error"]
    r = client.post("/api/approvals", json=_body(handler="signal_send", handler_args={"to": "bob"}))
    assert r.status_code == 400 and "E.164" in r.json()["error"]


# ---- decisions ---------------------------------------------------------------

def test_approve_then_409_on_reapprove(client):
    pid = client.post("/api/approvals", json=_body()).json()["id"]
    r = client.post(f"/api/approvals/{pid}/approve", json={"note": "go"})
    assert r.status_code == 200
    rec = r.json()
    assert rec["status"] == "approved" and rec["decision"]["note"] == "go"
    assert rec["decision"]["by"] == "frank" and rec["edited_draft"] is None
    again = client.post(f"/api/approvals/{pid}/approve", json={})
    assert again.status_code == 409 and again.json()["status"] == "approved"
    rej = client.post(f"/api/approvals/{pid}/reject", json={})
    assert rej.status_code == 409
    assert client.get("/api/approvals/count").json() == {"pending": 0}
    hist = client.get("/api/approvals?status=history").json()
    assert [p["id"] for p in hist["items"]] == [pid]


def test_edit_then_approve_records_edited_draft(client):
    pid = client.post("/api/approvals", json=_body()).json()["id"]
    r = client.post(f"/api/approvals/{pid}/approve",
                    json={"edited_draft": {"text": "Running 30 late, sorry."}})
    rec = r.json()
    assert rec["status"] == "approved"
    assert rec["edited_draft"] == {"text": "Running 30 late, sorry."}
    assert rec["draft"]["text"] == "Running 20 late, start without me."  # original kept


def test_reject_with_note(client):
    pid = client.post("/api/approvals", json=_body()).json()["id"]
    r = client.post(f"/api/approvals/{pid}/reject", json={"note": "not today"})
    assert r.json()["status"] == "rejected" and r.json()["decision"]["note"] == "not today"
    assert client.post("/api/approvals/missing/approve", json={}).status_code == 404


def test_expiry_sweep_on_list_and_count(client, monkeypatch):
    pid = client.post("/api/approvals", json=_body(expires_hours=1)).json()["id"]
    assert client.get("/api/approvals/count").json()["pending"] == 1
    real_now = approvals._now_ms()
    monkeypatch.setattr(approvals, "_now_ms", lambda: real_now + 2 * 3600 * 1000)
    assert client.get("/api/approvals/count").json()["pending"] == 0
    rec = client.get(f"/api/approvals/{pid}").json()
    assert rec["status"] == "expired" and rec["decision"]["by"] == "system"
    assert client.post(f"/api/approvals/{pid}/approve", json={}).status_code == 409


# ---- handlers -----------------------------------------------------------------

def test_signal_handler_runs_on_approve(client, monkeypatch, tmp_path):
    calls = []

    def fake_run(argv, **kw):
        calls.append((argv, kw["env"].get("SIGNAL_TO")))

        class R:
            returncode = 0
            stdout = ""
            stderr = ""
        return R()

    fake_bin = tmp_path / "signal-notify"
    fake_bin.write_text("#!/bin/sh\nexit 0\n")
    fake_bin.chmod(0o755)
    monkeypatch.setenv("APPROVAL_SIGNAL_NOTIFY", str(fake_bin))
    monkeypatch.setattr(approvals.subprocess, "run", fake_run)
    pid = client.post("/api/approvals", json=_body(handler="signal_send",
                                                   handler_args={"to": "+16175550100"})).json()["id"]
    rec = client.post(f"/api/approvals/{pid}/approve",
                      json={"edited_draft": {"text": "edited body"}}).json()
    assert rec["status"] == "executed"
    assert calls == [([str(fake_bin), "edited body"], "+16175550100")]
    # second approve never re-runs the handler
    assert client.post(f"/api/approvals/{pid}/approve", json={}).status_code == 409
    assert len(calls) == 1


def test_handler_failure_sets_failed(client, monkeypatch, tmp_path):
    fake_bin = tmp_path / "signal-notify"
    fake_bin.write_text("#!/bin/sh\necho 'signal-notify: send failed: boom' >&2\nexit 1\n")
    fake_bin.chmod(0o755)
    monkeypatch.setenv("APPROVAL_SIGNAL_NOTIFY", str(fake_bin))
    pid = client.post("/api/approvals", json=_body(handler="signal_send")).json()["id"]
    rec = client.post(f"/api/approvals/{pid}/approve", json={}).json()
    assert rec["status"] == "failed"
    assert "boom" in rec["result"]
    assert client.get("/api/approvals/count").json()["pending"] == 0


def test_handler_missing_binary_is_failed_not_500(client, monkeypatch):
    monkeypatch.setenv("APPROVAL_SIGNAL_NOTIFY", "/nonexistent/signal-notify")
    pid = client.post("/api/approvals", json=_body(handler="signal_send")).json()["id"]
    r = client.post(f"/api/approvals/{pid}/approve", json={})
    assert r.status_code == 200 and r.json()["status"] == "failed"
    assert "not found" in r.json()["result"]


def test_none_handler_stays_approved(client):
    pid = client.post("/api/approvals", json=_body(handler="none")).json()["id"]
    assert client.post(f"/api/approvals/{pid}/approve", json={}).json()["status"] == "approved"


# ---- durability -----------------------------------------------------------------

def test_atomic_store_survives_simulated_crash(monkeypatch):
    fields = approvals.validate_proposal(_body(title="keep me"))
    approvals.create(fields)
    path = approvals._store_file()
    before = path.read_bytes()

    def boom(p, text):
        # Mimic a crash after the tmp file is opened but before os.replace.
        tmp = p.parent / f".{p.name}.crash.tmp"
        tmp.write_text(text[: len(text) // 2])
        raise OSError("disk full")

    with mock.patch.object(approvals.fsutil, "atomic_write_text", boom):
        with pytest.raises(OSError):
            approvals.create(approvals.validate_proposal(_body(title="lost")))
    assert path.read_bytes() == before
    assert [p["title"] for p in approvals.list_items("pending")] == ["keep me"]


def test_corrupt_store_is_quarantined_not_wiped():
    approvals.create(approvals.validate_proposal(_body()))
    path = approvals._store_file()
    path.write_text("{not json")
    assert approvals.pending_count() == 0
    assert any(p.name.startswith("store.json.corrupt-") for p in path.parent.iterdir())


def test_history_cap(monkeypatch):
    monkeypatch.setattr(approvals, "HISTORY_CAP", 3)
    ids = [approvals.create(approvals.validate_proposal(_body(title=str(i))))["id"] for i in range(5)]
    for pid in ids:
        approvals.reject(pid)
    approvals.create(approvals.validate_proposal(_body(title="new")))
    hist = approvals.list_items("history")
    assert len(hist) == 3 and [p["title"] for p in hist] == ["4", "3", "2"]
    assert approvals.pending_count() == 1


# ---- push -----------------------------------------------------------------------

def test_push_debouncer_logic():
    d = approvals.PushDebouncer(window_ms=60_000)
    assert d.arrive(1_000) == "send"
    assert d.arrive(2_000) == "defer"
    assert d.arrive(3_000) == "defer"
    assert d.deferred == 2
    assert d.flush(30_000) == 0            # not due yet
    assert d.due_in_ms(30_000) == 31_000
    assert d.flush(61_000) == 2            # window closed: one batched push
    assert d.deferred == 0
    assert d.arrive(62_000) == "defer"     # the batch push restarted the window
    assert d.arrive(121_000) == "send"


def test_create_pushes_once_then_batches(client, _quiet_push, monkeypatch):
    sent = _quiet_push
    scheduled = []
    monkeypatch.setattr(approvals.asyncio, "create_task", lambda coro: scheduled.append(coro) or _Fake())
    client.post("/api/approvals", json=_body(title="A", summary="line one\nline two"))
    assert len(sent) == 1
    assert sent[0]["title"] == "A" and sent[0]["body"] == "line one"
    assert sent[0]["url"] == "/#approvals" and sent[0]["kind"] == "approval"
    client.post("/api/approvals", json=_body(title="B"))
    client.post("/api/approvals", json=_body(title="C"))
    assert len(sent) == 1                      # suppressed inside the window
    assert len(scheduled) == 1                 # one deferred flush task
    # Fire the deferred flush as if the window had elapsed.
    monkeypatch.setattr(approvals.asyncio, "sleep", _no_sleep)
    real_now = approvals._now_ms()
    monkeypatch.setattr(approvals, "_now_ms", lambda: real_now + 61_000)
    asyncio.run(scheduled[0])
    assert len(sent) == 2
    assert sent[1]["title"] == "3 approvals waiting"
    assert "2 new" in sent[1]["body"]


def test_no_push_for_decided_items(client, _quiet_push, monkeypatch):
    sent = _quiet_push
    scheduled = []
    monkeypatch.setattr(approvals.asyncio, "create_task", lambda coro: scheduled.append(coro) or _Fake())
    a = client.post("/api/approvals", json=_body(title="A")).json()["id"]
    b = client.post("/api/approvals", json=_body(title="B")).json()["id"]
    client.post(f"/api/approvals/{a}/reject", json={})
    client.post(f"/api/approvals/{b}/approve", json={})
    assert len(sent) == 1
    monkeypatch.setattr(approvals.asyncio, "sleep", _no_sleep)
    real_now = approvals._now_ms()
    monkeypatch.setattr(approvals, "_now_ms", lambda: real_now + 61_000)
    asyncio.run(scheduled[0])
    assert len(sent) == 1                      # nothing pending: batch push skipped


def test_push_failure_does_not_block_create(client, monkeypatch):
    async def explode(payload):
        raise RuntimeError("push down")

    monkeypatch.setattr(push, "send", explode)
    r = client.post("/api/approvals", json=_body())
    assert r.status_code == 200 and r.json()["status"] == "pending"


# ---- auth -----------------------------------------------------------------------

def test_script_token_enforced_on_create(client, monkeypatch):
    monkeypatch.setenv("FOLLOWUP_TOKEN", "sekret")
    assert client.post("/api/approvals", json=_body()).status_code == 401
    ok = client.post("/api/approvals", json=_body(), headers={"X-Workspace-Token": "sekret"})
    assert ok.status_code == 200


class _Fake:
    def done(self):
        return False


async def _no_sleep(_s):
    return None


# --- bin/approval inbox URL: derived from this box, never hardcoded -----------
def _load_cli():
    import importlib.machinery
    import importlib.util
    import pathlib

    path = pathlib.Path(__file__).resolve().parents[2] / "bin" / "approval"
    loader = importlib.machinery.SourceFileLoader("approval_cli", str(path))
    spec = importlib.util.spec_from_loader("approval_cli", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def test_inbox_url_uses_this_boxes_tailnet_name(monkeypatch):
    cli = _load_cli()
    monkeypatch.delenv("APPROVAL_INBOX_URL", raising=False)

    class Done:
        stdout = '{"Self": {"DNSName": "box.example-net.ts.net."}}'

    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: Done())
    assert cli.inbox_url() == "https://box.example-net.ts.net:8443/#approvals"


def test_inbox_url_without_tailscale_falls_back_to_hostname_not_localhost(monkeypatch):
    cli = _load_cli()
    monkeypatch.delenv("APPROVAL_INBOX_URL", raising=False)

    def missing(*a, **k):
        raise FileNotFoundError("tailscale")

    monkeypatch.setattr(cli.subprocess, "run", missing)
    monkeypatch.setattr(cli.socket, "gethostname", lambda: "box")
    assert cli.inbox_url() == "https://box:8443/#approvals"


def test_inbox_url_env_override_wins(monkeypatch):
    cli = _load_cli()
    monkeypatch.setenv("APPROVAL_INBOX_URL", "https://other.example:1/")
    assert cli.inbox_url() == "https://other.example:1/#approvals"

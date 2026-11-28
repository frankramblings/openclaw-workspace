"""Siri bridge: thread creation under agent:siri:web-<id>, schedule context kept
out of displayed history, speech cleanup, request log, and the 3-day sweep."""
import json
import time

import pytest
from fastapi.testclient import TestClient

from backend import config, history_display, siri, sessions_store
from backend.app import app

client = TestClient(app)


@pytest.fixture(autouse=True)
def _stub(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(siri, "NOW_FILE", tmp_path / "NOW.md")
    calls = []

    async def fake_gateway(key, agent, message):
        calls.append((key, agent, message))
        return "**Tomorrow** you have two things.\n- Eleven with Morgan\n\nNext step: nap"

    async def fake_title(text):
        return "Tomorrow's schedule"

    monkeypatch.setattr(siri, "_ask_gateway", fake_gateway)
    monkeypatch.setattr(siri.chat_turn, "_generate_ai_title", fake_title)
    return calls


def test_clean_for_speech_strips_markdown_and_closers():
    out = siri.clean_for_speech("**Hi** — here:\n- one\n- two\n\nNext step: do it\nSee [docs](https://x.y)")
    assert "*" not in out and "—" not in out and "Next step" not in out
    assert "http" not in out and "docs" in out and "one" in out


def test_new_thread_key_name_and_reply(_stub, tmp_path):
    (tmp_path / "NOW.md").write_text(
        "# NOW.md\n\n## Today, Sunday\n- 10:00 AM to 12:00 PM: HKRS (Book Club)\n\n"
        "## Tomorrow, Monday\n- Nothing scheduled.\n\n## Next timed event\n- x\n")
    r = client.post("/api/siri/ask", json={"text": "what's tomorrow?"})
    j = r.json()
    assert r.status_code == 200 and j["ok"] and j["thread"]
    assert "Next step" not in j["reply"] and "*" not in j["reply"]
    rec = sessions_store.get(j["thread"])
    assert rec["sessionKey"] == f"agent:siri:web-{j['thread']}"
    assert rec["gary_terminal"] is False and rec["unread"] is True
    key, agent, msg = _stub[0]
    assert key == rec["sessionKey"] and agent == "siri"
    assert "Today (Sunday), 1 event: 10:00 AM to 12:00 PM: HKRS. Tomorrow (Monday): nothing scheduled." in msg
    assert msg.endswith("Frank said: what's tomorrow?")
    log = [json.loads(l) for l in (config.DATA_DIR / "siri_requests.jsonl").read_text().splitlines()]
    assert log[0]["thread"] == j["thread"] and log[0]["new"] is True and log[0]["ok"] is True


def test_followup_reuses_thread_and_retitles_once(_stub):
    first = client.post("/api/siri/ask", json={"text": "one"}).json()
    assert sessions_store.get(first["thread"])["name"] in ("🎙 Siri · one", "🎙 Siri · Tomorrow's schedule")
    second = client.post("/api/siri/ask", json={"text": "two", "thread": first["thread"]}).json()
    assert second["thread"] == first["thread"]
    assert len(_stub) == 2 and _stub[1][0] == _stub[0][0]


def test_gateway_failure_returns_speakable_fallback(monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("gateway down")
    monkeypatch.setattr(siri, "_ask_gateway", boom)
    j = client.post("/api/siri/ask", json={"text": "hi"}).json()
    assert j["ok"] is False and j["reply"] == siri.FALLBACK_REPLY and j["thread"]


def test_empty_text_rejected():
    assert client.post("/api/siri/ask", json={"text": "  "}).status_code == 400


def test_history_display_hides_context_block():
    stored = ("[Sun 2026-10-18 13:20 EDT] [Siri context, not spoken by Frank] Schedule (Eastern). "
              "Today: a. Tomorrow: b.\nFrank said: what's next?")
    assert history_display.history_display_text(stored) == "what's next?"
    assert history_display.history_display_text("plain message") == "plain message"


def test_sweep_archives_only_stale_unopened_siri_threads():
    old = int(time.time() * 1000) - 4 * 86400 * 1000
    def mk(**kw):
        rec = sessions_store.create(name="🎙 Siri", agent="siri")
        sessions_store.update(rec["id"], touch=False, **kw)
        data = sessions_store._load()
        for s in data["sessions"]:
            if s["id"] == rec["id"]:
                s["updated"] = old
        sessions_store._save(data)
        return rec["id"]
    stale = mk(unread=True)
    opened = mk(unread=False)
    starred = mk(unread=True, important=True)
    plain = sessions_store.create(name="regular chat")["id"]
    r = client.post("/api/siri/sweep").json()
    assert r["archived"] == 1
    assert sessions_store.get(stale)["archived"] is True
    assert not sessions_store.get(opened)["archived"]
    assert not sessions_store.get(starred)["archived"]
    assert not sessions_store.get(plain)["archived"]


def test_quiet_source_files_into_archived_project_without_unread(_stub):
    from backend import projects_store
    first = client.post("/api/siri/ask", json={"text": "who played bass on taxman", "source": "garydot"}).json()
    rec = sessions_store.get(first["thread"])
    proj = projects_store.find_by_name("Gary Dot")
    assert proj and proj["archived"] is True
    assert rec["folder"] == proj["id"] and rec["unread"] is False
    assert rec["name"].startswith("🔊 Gary Dot · ")
    second = client.post("/api/siri/ask", json={"text": "and drums?", "thread": first["thread"], "source": "garydot"}).json()
    assert second["thread"] == first["thread"]
    assert sessions_store.get(first["thread"])["unread"] is False
    # a second Dot conversation reuses the same project
    other = client.post("/api/siri/ask", json={"text": "time?", "source": "garydot"}).json()
    assert sessions_store.get(other["thread"])["folder"] == proj["id"]
    assert len([p for p in projects_store.list_projects() if p["name"] == "Gary Dot"]) == 1

"""Images the agent shares are indexed in the gateway's state database."""
import sqlite3

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import config, uploads

KEY = "agent:main:web-abc"
URL = "/api/chat/media/outgoing/agent%3Amain%3Aweb-abc/{}/full"


@pytest.fixture
def client(tmp_path, monkeypatch):
    media = tmp_path / "media" / "outgoing" / "originals"
    media.mkdir(parents=True)
    (media / "pic.jpg").write_bytes(b"jpeg-bytes")
    (tmp_path / "secret.txt").write_text("no")
    db = tmp_path / "state" / "openclaw.sqlite"
    db.parent.mkdir()
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE managed_outgoing_image_records (attachment_id TEXT,"
                " session_key TEXT, original_media_root TEXT, original_media_subdir TEXT,"
                " original_media_id TEXT, original_content_type TEXT)")
    root = str(tmp_path / "media")
    con.executemany(
        "INSERT INTO managed_outgoing_image_records VALUES (?,?,?,?,?,?)",
        [("good", KEY, root, "outgoing/originals", "pic.jpg", "image/jpeg"),
         ("gone", KEY, root, "outgoing/originals", "missing.jpg", "image/jpeg"),
         ("escape", KEY, root, "..", "secret.txt", "image/jpeg")])
    con.commit()
    con.close()
    monkeypatch.setattr(config, "OPENCLAW_HOME", tmp_path)
    monkeypatch.setattr(uploads, "GATEWAY_STATE_DB", db)
    app = FastAPI()
    app.include_router(uploads.router)
    return TestClient(app)


def test_serves_image_recorded_in_gateway_db(client):
    r = client.get(URL.format("good"))
    assert r.status_code == 200
    assert r.content == b"jpeg-bytes"
    assert r.headers["content-type"] == "image/jpeg"


@pytest.mark.parametrize("attachment_id", ["unknown", "gone", "escape"])
def test_refuses_unknown_missing_and_outside_media(client, attachment_id):
    assert client.get(URL.format(attachment_id)).status_code == 404


def test_refuses_another_sessions_image(client):
    assert client.get("/api/chat/media/outgoing/agent%3Amain%3Aother/good/full").status_code == 404


def test_missing_database_is_a_404(client, monkeypatch, tmp_path):
    monkeypatch.setattr(uploads, "GATEWAY_STATE_DB", tmp_path / "nope.sqlite")
    assert client.get(URL.format("good")).status_code == 404

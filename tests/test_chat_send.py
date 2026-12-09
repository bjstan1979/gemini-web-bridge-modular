"""Tests for POST /api/chat/send — sending a prompt together with attachments.

Background: the Companion UI could upload a file and (optionally) inject it into
Gemini's composer, but nothing ever *submitted* it. Chips piled up unread and the
model kept answering that it could not see the uploaded archive. `/api/chat/send`
closes that gap by running a real turn through `execute_web_turn`.

These tests drive the endpoint with a fake extension so no browser is required.
"""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any, Dict, List

import pytest
from fastapi.testclient import TestClient

from bridge import server as srv


class FakeWS:
    """Captures the SEND_PROMPT payload the turn would have sent."""

    def __init__(self) -> None:
        self.sent: List[Dict[str, Any]] = []

    async def send_text(self, raw: str) -> None:
        import json

        self.sent.append(json.loads(raw))


class FakeExt:
    """Minimal stand-in for ExtensionConnection; snapshot() reads these."""

    def __init__(self) -> None:
        self.client_id = "ext_test"
        self.ws = FakeWS()
        self.profile_id = "default"
        self.url = "https://gemini.google.com/app/test"
        self.version = "1.4.0-bridge"
        self.tab_id = 1
        self.active_model = "Neon"
        self.thinking_level = "Default"
        self.chat_mode = "Task"
        self.available_models: List[str] = []
        self.available_thinking_levels: List[str] = []
        self.editor_ready = True
        self.aa_stats: Dict[str, Any] = {}

    async def send_json(self, payload: Dict[str, Any]) -> None:  # pragma: no cover
        await self.ws.send_text(__import__("json").dumps(payload))


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    # Redirect the media store so uploads land in a temp dir.
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    monkeypatch.setattr(srv, "MEDIA_DIR", media_dir)
    monkeypatch.setattr(srv.state, "media_store", srv.MediaStore(media_dir, base_http_url="http://test"))

    ext = FakeExt()
    monkeypatch.setattr(srv.state, "get_active_extension", lambda: ext)

    # Replace the real turn driver with one that immediately answers, echoing the
    # attachments it was handed so the test can assert on them.
    async def fake_turn(ext_arg, prompt_text, images, **kwargs):
        yield {"kind": "thought", "text": "thinking"}
        names = ", ".join(img.get("filename", "?") for img in images)
        yield {"kind": "delta", "text": f"answer to [{prompt_text}] with [{names}]"}
        yield {"kind": "done"}

    monkeypatch.setattr(srv, "execute_web_turn", fake_turn)

    return TestClient(srv.app, headers={"x-goog-api-key": srv.state.token})


def _upload(client: TestClient, name: str, payload: bytes = b"PK\x03\x04test") -> Dict[str, Any]:
    files = {"file": (name, payload, "application/zip")}
    resp = client.post("/api/media/upload", files=files, data={"inject": "false"})
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_send_prompt_with_attachment(client: TestClient) -> None:
    up = _upload(client, "gemini-web-bridge-modular.zip")
    stored = up["item"]["filename"]

    resp = client.post(
        "/api/chat/send",
        json={"text": "please review", "attachments": [stored]},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()

    assert body["ok"] is True
    assert body["attachments_sent"] == [stored]
    assert body["attachment_errors"] == []
    # The answer proves the turn actually ran with the file attached.
    assert "please review" in body["answer"]
    # Crucially, the model must see the *user's* name, not the internal
    # `up_<ts>_NN` disk name -- that was the root cause of "I can't see it".
    assert "gemini-web-bridge-modular.zip" in body["answer"]


def test_send_text_only(client: TestClient) -> None:
    resp = client.post("/api/chat/send", json={"text": "hello"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    assert body["attachments_sent"] == []
    assert "hello" in body["answer"]


def test_send_rejects_empty_request(client: TestClient) -> None:
    resp = client.post("/api/chat/send", json={"text": "   ", "attachments": []})
    assert resp.status_code == 400
    assert "text and/or" in resp.json()["detail"]


def test_send_rejects_path_traversal(client: TestClient) -> None:
    resp = client.post(
        "/api/chat/send",
        json={"text": "x", "attachments": ["../../../etc/passwd"]},
    )
    # Nothing usable -> a clear 400 rather than silently sending a bare prompt.
    assert resp.status_code == 400
    body = resp.json()
    assert body["ok"] is False
    assert any("not found" in e for e in body["errors"])


def test_send_rejects_internal_index_file(client: TestClient) -> None:
    resp = client.post("/api/chat/send", json={"text": "x", "attachments": ["_index.json"]})
    assert resp.status_code == 400
    assert resp.json()["ok"] is False


def test_send_reports_partial_attachment_failures(client: TestClient) -> None:
    up = _upload(client, "real.zip")
    stored = up["item"]["filename"]

    resp = client.post(
        "/api/chat/send",
        json={"text": "go", "attachments": [stored, "missing.zip"]},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    # The good one still goes through, and the bad one is reported.
    assert body["attachments_sent"] == [stored]
    assert any("missing.zip" in e for e in body["attachment_errors"])


def test_send_caps_attachment_count(client: TestClient) -> None:
    too_many = [f"f{i}.zip" for i in range(srv.MAX_ATTACHMENTS_PER_TURN + 1)]
    resp = client.post("/api/chat/send", json={"text": "x", "attachments": too_many})
    assert resp.status_code == 400
    assert "Too many attachments" in resp.json()["detail"]


def test_send_requires_extension(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(srv.state, "get_active_extension", lambda: None)
    resp = client.post("/api/chat/send", json={"text": "hi"})
    assert resp.status_code == 503


def test_upload_stages_original_filename_for_composer(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """The composer chip must carry the user's filename, not `up_<ts>_NN`."""
    captured: List[Dict[str, Any]] = []

    async def fake_ext_request(ext, message, timeout_s=25.0):
        captured.extend(message.get("images") or [])
        return {"ok": True}

    monkeypatch.setattr(srv.state, "send_ext_request", fake_ext_request)

    resp = client.post(
        "/api/media/upload",
        files={"file": ("项目源码.zip", b"PKtest", "application/zip")},
        data={"inject": "true"},
    )
    assert resp.status_code == 200, resp.text
    assert captured, "nothing was injected into the composer"
    assert captured[0]["filename"] == "项目源码.zip", (
        "the composer must show the user's filename; the internal disk name made "
        "the model report that the upload never arrived"
    )


def test_ui_upload_does_not_stage_attachments(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Uploading through the Companion must only store the file.

    Mirroring the CLI: the attachment is attached once, at send time, by
    /api/chat/send. Staging it into the composer during upload as well produced
    two copies of the same file in a single turn.
    """
    injected: List[Dict[str, Any]] = []

    async def fake_ext_request(ext, message, timeout_s=25.0):
        injected.extend(message.get("images") or [])
        return {"ok": True}

    monkeypatch.setattr(srv.state, "send_ext_request", fake_ext_request)

    resp = client.post(
        "/api/media/upload",
        files={"file": ("pkg.zip", b"PKtest", "application/zip")},
        data={"inject": "false"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["injected"] is False
    assert injected == [], "upload must not push the file into the composer"

    # And a later send carries it exactly once.
    stored = resp.json()["item"]["filename"]
    sent = client.post("/api/chat/send", json={"text": "go", "attachments": [stored]})
    assert sent.status_code == 200, sent.text
    assert sent.json()["attachments_sent"] == [stored]
    assert sent.json()["answer"].count("pkg.zip") == 1

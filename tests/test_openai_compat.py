"""Automated tests for OpenAI Chat Completions local adapter and CLI stdin/--json mode."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Dict, List

import pytest
from fastapi.testclient import TestClient

from bridge import cli as bridge_cli
from bridge import server as srv
from bridge.protocols.openai_chat import (
    build_openai_models_response,
    openai_chat_to_gemini_body,
)

TINY_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)


def test_openai_translation_multiturn_images_and_tool_role() -> None:
    req = {
        "model": "gemini-web",
        "messages": [
            {"role": "system", "content": "Be concise."},
            {"role": "user", "content": "Open app.py"},
            {"role": "assistant", "content": "Opened app.py."},
            {"role": "tool", "name": "read_file", "content": "print(123)"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Inspect this screenshot"},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{TINY_PNG_B64}"}},
                ],
            },
        ],
    }
    gb = openai_chat_to_gemini_body(req)
    assert gb["systemInstruction"]["parts"][0]["text"] == "Be concise."
    assert len(gb["contents"]) == 4
    assert gb["contents"][1]["role"] == "model"
    assert gb["contents"][2]["parts"][0]["functionResponse"]["name"] == "read_file"
    last_parts = gb["contents"][-1]["parts"]
    assert last_parts[0]["text"] == "Inspect this screenshot"
    assert last_parts[1]["inlineData"]["mimeType"] == "image/png"
    assert last_parts[1]["inlineData"]["data"] == TINY_PNG_B64

    models = build_openai_models_response()
    assert models["object"] == "list"
    assert any(m["id"] == "gemini-web" for m in models["data"])


def test_cli_non_interactive_stdin_resolution() -> None:
    assert bridge_cli._resolve_non_interactive_prompt(None, True, "") is None
    assert bridge_cli._resolve_non_interactive_prompt("hello", True, "") == "hello"
    assert bridge_cli._resolve_non_interactive_prompt("-", False, "piped body\n") == "piped body"
    assert bridge_cli._resolve_non_interactive_prompt(None, False, "only pipe\n") == "only pipe"
    merged = bridge_cli._resolve_non_interactive_prompt("Explain", False, "Traceback line 1")
    assert merged is not None and "Explain" in merged and "Traceback line 1" in merged


def test_openai_endpoints_e2e_stream_and_non_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(srv, "HANDOFFS_DIR", tmp_path / "handoffs")
    monkeypatch.setattr(srv, "USAGE_LEDGER_PATH", tmp_path / "usage.jsonl")
    (tmp_path / "handoffs").mkdir()
    monkeypatch.setattr(srv.state, "media_store", srv.MediaStore(tmp_path / "media"))
    srv.state.session.reset()
    srv.state.session.pending_handoff_brief = ""
    srv.state.extensions.clear()

    token = srv.state.token
    bearer_headers = {"Authorization": f"Bearer {token}"}
    goog_headers = {"x-goog-api-key": token}

    with TestClient(srv.app) as client:
        # 1) /v1/models returns OpenAI schema for Bearer auth, Gemini schema for x-goog-api-key
        r_oa_models = client.get("/v1/models", headers=bearer_headers)
        assert r_oa_models.status_code == 200
        assert r_oa_models.json()["object"] == "list"
        assert any(m["id"] == "gemini-web" for m in r_oa_models.json()["data"])

        r_gm_models = client.get("/v1/models", headers=goog_headers)
        assert r_gm_models.status_code == 200
        assert "models" in r_gm_models.json()

        r_unauth = client.post("/v1/chat/completions", json={"model": "gemini-web", "messages": []})
        assert r_unauth.status_code == 401

        captured_prompts: List[str] = []
        captured_images: List[int] = []

        with client.websocket_connect(f"/ws/extension?token={token}&profileId=default") as ws:
            ws.send_json(
                {
                    "type": "HELLO",
                    "version": "1.3.1-bridge",
                    "clientId": "mock_openai",
                    "profileId": "default",
                    "tabId": 77,
                    "url": "https://gemini.google.com/app",
                    "activeModel": "Neon",
                    "editorReady": True,
                }
            )
            assert client.get("/api/health").json()["extension_connected"] is True

            def responder() -> None:
                for _ in range(2):
                    cmd = ws.receive_json()
                    if cmd["type"] != "SEND_PROMPT":
                        continue
                    captured_prompts.append(cmd["text"])
                    captured_images.append(len(cmd.get("images") or []))
                    tid = cmd["turnId"]
                    ws.send_json({"type": "THOUGHT_DELTA", "turnId": tid, "delta": "step 1 thought"})
                    ws.send_json({"type": "STREAM_DELTA", "turnId": tid, "delta": "Answer "})
                    ws.send_json(
                        {
                            "type": "TURN_DONE",
                            "turnId": tid,
                            "finalText": "Answer complete!",
                            "toolCards": 0,
                        }
                    )

            t = threading.Thread(target=responder)
            t.start()

            # 2) Streaming OpenAI request with system + history + image + include_usage
            r_stream = client.post(
                "/v1/chat/completions",
                headers=bearer_headers,
                json={
                    "model": "gemini-web",
                    "stream": True,
                    "stream_options": {"include_usage": True},
                    "messages": [
                        {"role": "system", "content": "You are a strict reviewer."},
                        {"role": "user", "content": "First question"},
                        {"role": "assistant", "content": "First answer"},
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": "Second question"},
                                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{TINY_PNG_B64}"}},
                            ],
                        },
                    ],
                },
            )

            # 3) Non-streaming OpenAI request
            r_sync = client.post(
                "/v1/chat/completions",
                headers=bearer_headers,
                json={
                    "model": "gemini-2.5-pro",
                    "stream": False,
                    "messages": [{"role": "user", "content": "Hello sync"}],
                },
            )
            t.join(timeout=5)

            assert r_stream.status_code == 200
            raw_lines = [ln for ln in r_stream.text.splitlines() if ln.startswith("data: ")]
            assert raw_lines[-1] == "data: [DONE]"
            frames = [json.loads(ln[6:]) for ln in raw_lines[:-1]]
            content_acc = "".join(
                (f["choices"][0]["delta"].get("content") or "") for f in frames
            )
            reason_acc = "".join(
                (f["choices"][0]["delta"].get("reasoning_content") or "") for f in frames
            )
            assert content_acc == "Answer complete!"
            assert "step 1 thought" in reason_acc
            assert frames[-1]["choices"][0]["finish_reason"] == "stop"
            assert "usage" in frames[-1]

            # Verify system + history + image reached extension
            assert "You are a strict reviewer." in captured_prompts[0]
            assert "First answer" in captured_prompts[0]
            assert captured_images[0] == 1

            # Verify non-streaming JSON schema
            assert r_sync.status_code == 200
            data_sync = r_sync.json()
            assert data_sync["object"] == "chat.completion"
            assert data_sync["model"] == "gemini-2.5-pro"
            assert data_sync["choices"][0]["message"]["content"] == "Answer complete!"
            assert "step 1 thought" in data_sync["choices"][0]["message"]["reasoning_content"]
            assert data_sync["usage"]["total_tokens"] > 0

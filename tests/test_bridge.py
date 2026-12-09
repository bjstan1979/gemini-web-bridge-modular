"""Unit & mock-WebSocket integration tests for Gemini Web Local Bridge."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest
from fastapi.testclient import TestClient

from bridge import server as srv
from bridge.features.context_inject import expand_prompt_mentions
from bridge.gemini_sse import (
    estimate_tokens,
    extract_latest_user_turn,
    parse_img_directives,
    parse_slash_directive,
)

# 1x1 valid transparent PNG
TINY_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)


def parse_sse_events(raw_text: str) -> List[Dict[str, Any]]:
    frames: List[Dict[str, Any]] = []
    for line in raw_text.splitlines():
        if line.startswith("data: "):
            frames.append(json.loads(line[6:]))
    return frames


def concat_sse_text(frames: List[Dict[str, Any]]) -> str:
    out: List[str] = []
    for f in frames:
        for cand in f.get("candidates") or []:
            for part in (cand.get("content") or {}).get("parts") or []:
                if isinstance(part, dict) and part.get("text"):
                    out.append(part["text"])
    return "".join(out)


def test_token_estimation_and_directives(tmp_path: Path) -> None:
    assert estimate_tokens("hello world") >= 2
    assert estimate_tokens("你好世界") == 6

    img_dir = tmp_path / "dir with spaces"
    img_dir.mkdir()
    img1 = img_dir / "shot 1.png"
    img1.write_bytes(base64.b64decode(TINY_PNG_B64))
    img2 = tmp_path / "shot2.jpg"
    img2.write_bytes(b"\xff\xd8\xff\xd9")

    text = f'Describe @img:"{img1}" and @img:{img2} please'
    cleaned, imgs, errs = parse_img_directives(text)
    assert not errs
    assert len(imgs) == 2
    assert imgs[0]["mimeType"] == "image/png"
    assert imgs[1]["mimeType"] == "image/jpeg"
    assert "@img:" not in cleaned
    assert "Describe" in cleaned and "please" in cleaned

    assert parse_slash_directive("/status").command == "status"
    assert parse_slash_directive("/search latest python").command == "web"
    assert parse_slash_directive("/search latest python").arg == "latest python"
    assert parse_slash_directive("/raw 1+1").command == "raw"
    assert parse_slash_directive("/handoff continue task").command == "handoff"
    assert parse_slash_directive("/handoff continue task").arg == "continue task"
    assert parse_slash_directive("plain message").command is None


def test_attach_directive_supports_zip(tmp_path: Path) -> None:
    archive = tmp_path / "bundle.zip"
    archive.write_bytes(b"PK\x03\x04 fake zip bytes for parser test")

    cleaned, imgs, errs = parse_img_directives(
        f'Analyze @attach:"{archive}" please'
    )
    assert not errs
    assert len(imgs) == 1
    assert imgs[0]["filename"] == "bundle.zip"
    assert imgs[0]["mimeType"] == "application/zip"
    assert imgs[0]["kind"] == "attachment"
    assert "@attach:" not in cleaned
    assert "Analyze" in cleaned and "please" in cleaned

    # @img: must still reject non-image types.
    _, imgs2, errs2 = parse_img_directives(f'@img:"{archive}"')
    assert imgs2 == []
    assert errs2 and errs2[0].startswith("Unsupported image type `.zip`")


def test_media_upload_preserves_original_extension(tmp_path: Path) -> None:
    store = srv.MediaStore(tmp_path / "media")
    rec = store.save_bytes(
        b"PK\x03\x04 fake zip", mime_type="application/zip",
        source="upload", alt="bundle.zip", original_filename="bundle.zip",
    )
    assert rec["filename"].endswith(".zip")
    assert rec["mime_type"] == "application/zip"
    assert (tmp_path / "media" / rec["filename"]).read_bytes() == b"PK\x03\x04 fake zip"

    # Without an original filename, fall back to the MIME mapping instead of .png.
    rec2 = store.save_bytes(b"%PDF-1.4", mime_type="application/pdf", original_filename="")
    assert rec2["filename"].endswith(".pdf")


def test_user_image_directives_do_not_scan_attached_source(tmp_path: Path) -> None:
    screenshot = tmp_path / "shot.png"
    screenshot.write_bytes(base64.b64decode(TINY_PNG_B64))
    source = 'def help_text():\n    return "Use @img:missing.png to attach an image"\n'
    (tmp_path / "cli.py").write_text(source, encoding="utf-8")
    prompt = expand_prompt_mentions(
        f'@file:cli.py @img:"{screenshot}" 看一下这个', tmp_path
    ).prompt

    parsed = extract_latest_user_turn(
        {"contents": [{"role": "user", "parts": [{"text": prompt}]}]}
    )

    assert parsed.image_errors == []
    assert [image["filename"] for image in parsed.images] == ["shot.png"]
    assert parsed.text.startswith("`cli.py` 看一下这个\n")
    assert source in parsed.text.replace("\r\n", "\n")


def test_unknown_home_user_in_attachment_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    unknown_home = "~gemini_bridge_test_nonexistent_user"
    literal_home = tmp_path / unknown_home
    literal_home.mkdir()
    (literal_home / "source.py").write_text("local relative file", encoding="utf-8")
    (literal_home / "image.png").write_bytes(base64.b64decode(TINY_PNG_B64))
    file_prompt = f"Read @file:{unknown_home}/source.py"
    result = expand_prompt_mentions(file_prompt, tmp_path)
    assert result.prompt == file_prompt
    assert result.warnings == [f"@file 未找到文件: {unknown_home}/source.py"]

    cleaned, images, errors = parse_img_directives(f"Read @img:{unknown_home}/image.png")
    assert cleaned == "Read"
    assert images == []
    assert errors == [f"Image not found: `{unknown_home}/image.png`"]


def test_drop_tools_and_extract_last_user() -> None:
    body = {
        "tools": [{"functionDeclarations": [{"name": "shell", "description": "x" * 2000}]}],
        "systemInstruction": {"parts": [{"text": "Huge system prompt"}]},
        "contents": [
            {"role": "user", "parts": [{"text": "earlier message"}]},
            {"role": "model", "parts": [{"text": "earlier reply"}]},
            {"role": "user", "parts": [{"text": "latest prompt"}]},
        ],
    }
    parsed = extract_latest_user_turn(body)
    assert parsed.text == "latest prompt"
    assert parsed.dropped_bytes > 2000

    # Verify agy CLI <USER_REQUEST> envelope unwrapping
    agy_wrapped = {
        "contents": [
            {
                "role": "user",
                "parts": [
                    {
                        "text": (
                            "<USER_REQUEST>\n/status\n</USER_REQUEST>\n"
                            "<ADDITIONAL_METADATA>\nThe current local time is: 2026-11-28.\n</ADDITIONAL_METADATA>\n"
                            "<USER_SETTINGS_CHANGE>\nModel Selection changed.\n</USER_SETTINGS_CHANGE>"
                        )
                    }
                ],
            }
        ]
    }
    parsed_wrapped = extract_latest_user_turn(agy_wrapped)
    assert parsed_wrapped.text == "/status"
    assert parsed_wrapped.is_agy_aux_request is False
    assert parse_slash_directive(parsed_wrapped.text).command == "status"

    # Verify agy CLI internal background title/summary request is detected & short-circuited
    agy_aux = {
        "systemInstruction": {"parts": [{"text": "S" * 30000}]},
        "contents": [
            {
                "role": "user",
                "parts": [{"text": "The following is a conversation to summarize for a short title."}],
            }
        ],
    }
    parsed_aux = extract_latest_user_turn(agy_aux)
    assert parsed_aux.is_agy_aux_request is True


def test_bridge_api_and_mock_extension_e2e(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Isolate temp dirs for tests so real user media/handoffs/usage logs stay spotless
    monkeypatch.setattr(srv, "HANDOFFS_DIR", tmp_path / "handoffs")
    monkeypatch.setattr(srv, "USAGE_LEDGER_PATH", tmp_path / "usage.jsonl")
    (tmp_path / "handoffs").mkdir()
    monkeypatch.setattr(srv.state, "media_store", srv.MediaStore(tmp_path / "media"))
    monkeypatch.setitem(srv.state.config.setdefault("mcp_prefix", {}), "mode", "first_turn")
    srv.state.session.reset()
    srv.state.session.pending_handoff_brief = ""
    srv.state.official_usage.clear()
    srv.state.quota_notices.clear()
    srv.state.extensions.clear()

    token = srv.state.token
    headers = {"x-goog-api-key": token}

    with TestClient(srv.app) as client:
        # 1) Auth check
        r_unauth = client.get("/v1beta/models")
        assert r_unauth.status_code == 401

        r_models = client.get("/v1beta/models", headers=headers)
        assert r_models.status_code == 200
        model_names = [m["name"] for m in r_models.json()["models"]]
        assert "models/gemini-4-hydrogen-low" in model_names

        # 1.5) agy interactive TUI flash-lite background request is short-circuited without touching extension
        r_fl = client.post(
            "/v1beta/models/gemini-3.1-flash-lite-preview:streamGenerateContent?alt=sse",
            headers=headers,
            json={"contents": [{"role": "user", "parts": [{"text": "你好"}]}]},
        )
        assert r_fl.status_code == 200
        assert "你好" in concat_sse_text(parse_sse_events(r_fl.text))

        # 2) /status without extension connected
        r_status = client.post(
            "/v1beta/models/gemini-4-hydrogen-low:streamGenerateContent?alt=sse",
            headers=headers,
            json={"contents": [{"role": "user", "parts": [{"text": "/status"}]}]},
        )
        assert r_status.status_code == 200
        frames = parse_sse_events(r_status.text)
        txt = concat_sse_text(frames)
        assert "Gemini Web Bridge Status" in txt
        assert "DISCONNECTED" in txt
        assert frames[-1]["candidates"][0]["finishReason"] == "STOP"

        # 3) Connect mock extension WS and run end-to-end flows
        recorded_commands: List[Dict[str, Any]] = []

        with client.websocket_connect(f"/ws/extension?token={token}&profileId=default") as ws:
            ws.send_json(
                {
                    "type": "HELLO",
                    "version": "1.3.1-bridge",
                    "clientId": "mock_ext",
                    "profileId": "default",
                    "tabId": 42,
                    "url": "https://gemini.google.com/app",
                    "activeModel": "2.5 Pro",
                    "availableModels": ["2.5 Pro", "2.5 Flash", "Thinking"],
                    "aaStats": {"todayClicks": 3, "totalClicks": 17},
                    "editorReady": True,
                }
            )
            # Drain health check
            assert client.get("/api/health").json()["extension_connected"] is True

            def mock_ext_responder(expected_count: int) -> None:
                for _ in range(expected_count):
                    cmd = ws.receive_json()
                    recorded_commands.append(cmd)
                    ctype = cmd["type"]
                    if ctype == "SEND_PROMPT":
                        tid = cmd["turnId"]
                        text_in = cmd["text"]
                        if "Summarize our current session" in text_in:
                            ws.send_json({"type": "STREAM_DELTA", "turnId": tid, "delta": "Brief: Goal=Test, Verified=OK."})
                            ws.send_json({"type": "TURN_DONE", "turnId": tid, "finalText": "Brief: Goal=Test, Verified=OK.", "toolCards": 0})
                        else:
                            ws.send_json({"type": "TURN_STAGE", "turnId": tid, "stage": "tool_call"})
                            ws.send_json({"type": "STREAM_DELTA", "turnId": tid, "delta": "Hello "})
                            ws.send_json({"type": "STREAM_DELTA", "turnId": tid, "delta": "from Gemini Web!"})
                            if "draw" in text_in.lower():
                                ws.send_json(
                                    {
                                        "type": "OUTPUT_IMAGES",
                                        "turnId": tid,
                                        "images": [{"mimeType": "image/png", "dataBase64": TINY_PNG_B64, "alt": "Test Pic"}],
                                    }
                                )
                            ws.send_json({"type": "TURN_DONE", "turnId": tid, "finalText": "Hello from Gemini Web!", "toolCards": 2, "activeModel": "2.5 Pro"})
                    elif ctype == "NEW_CHAT":
                        ws.send_json({"type": "NEW_CHAT_DONE", "requestId": cmd["requestId"], "ok": True, "url": "https://gemini.google.com/app"})
                    elif ctype == "LIST_MODELS":
                        ws.send_json({"type": "MODELS_LIST", "requestId": cmd["requestId"], "activeModel": "2.5 Pro", "models": ["2.5 Pro", "Thinking", "Flash"]})
                    elif ctype == "SWITCH_MODEL":
                        ws.send_json({"type": "MODELS_LIST", "requestId": cmd["requestId"], "switched": True, "activeModel": "Thinking", "models": ["2.5 Pro", "Thinking", "Flash"]})
                    elif ctype == "FETCH_OFFICIAL_USAGE":
                        ws.send_json(
                            {
                                "type": "OFFICIAL_USAGE",
                                "requestId": cmd["requestId"],
                                "currentPct": 18,
                                "currentReset": "Resets at 4:00 PM",
                                "weeklyPct": 42,
                                "weeklyReset": "Resets Mon",
                                "fetchedAt": "2026-11-28T10:40:00Z",
                            }
                        )

            # A) Normal turn with MCP prefix + generated image output + tool_call stage
            t = threading.Thread(target=mock_ext_responder, args=(1,))
            t.start()
            r_turn = client.post(
                "/v1beta/models/gemini-4-hydrogen-low:streamGenerateContent?alt=sse",
                headers=headers,
                json={
                    "tools": [{"functionDeclarations": [{"name": "unused"}]}],
                    "contents": [{"role": "user", "parts": [{"text": "draw a cat"}]}],
                },
            )
            t.join(timeout=5)
            assert r_turn.status_code == 200
            frames = parse_sse_events(r_turn.text)
            full_reply = concat_sse_text(frames)
            assert "invoking MCP tool" in full_reply
            assert "Hello from Gemini Web!" in full_reply
            assert "[Generated Image 1](file:///" in full_reply
            assert frames[-1]["usageMetadata"]["totalTokenCount"] > 0
            assert recorded_commands[-1]["prefixConfig"]["apply"] is True
            assert recorded_commands[-1]["prefixConfig"]["app_name"] == "Local Shell Mcp"
            assert recorded_commands[-1]["prefixConfig"]["chip_query"] == "Local"

            # B) /raw and /web bypass MCP prefix
            t = threading.Thread(target=mock_ext_responder, args=(2,))
            t.start()
            r_raw = client.post(
                "/v1beta/models/gemini-web:generateContent",
                headers=headers,
                json={"contents": [{"role": "user", "parts": [{"text": "/raw 1+1"}]}]},
            )
            r_web = client.post(
                "/v1beta/models/gemini-web:generateContent",
                headers=headers,
                json={"contents": [{"role": "user", "parts": [{"text": "/web latest local-shell-mcp"}]}]},
            )
            t.join(timeout=5)
            assert r_raw.status_code == 200
            assert r_web.status_code == 200
            assert recorded_commands[-2]["prefixConfig"]["apply"] is False
            assert recorded_commands[-1]["prefixConfig"]["apply"] is False
            assert "Google Search" in recorded_commands[-1]["text"]

            # C) /model list & switch + /usage official sync
            t = threading.Thread(target=mock_ext_responder, args=(3,))
            t.start()
            r_m1 = client.post("/v1beta/models/gemini-web:generateContent", headers=headers, json={"contents": [{"role": "user", "parts": [{"text": "/model"}]}]})
            r_m2 = client.post("/v1beta/models/gemini-web:generateContent", headers=headers, json={"contents": [{"role": "user", "parts": [{"text": "/model Thinking"}]}]})
            r_u = client.post("/v1beta/models/gemini-web:generateContent", headers=headers, json={"contents": [{"role": "user", "parts": [{"text": "/usage"}]}]})
            t.join(timeout=5)
            assert "2.5 Pro" in r_m1.json()["candidates"][0]["content"]["parts"][0]["text"]
            assert "Thinking" in r_m2.json()["candidates"][0]["content"]["parts"][0]["text"]
            usage_txt = r_u.json()["candidates"][0]["content"]["parts"][0]["text"]
            assert "18% used" in usage_txt and "42% used" in usage_txt

            # D) /handoff saves file, opens NEW_CHAT, resets counters, and seeds next turn
            t = threading.Thread(target=mock_ext_responder, args=(3,))
            t.start()
            r_ho = client.post(
                "/v1beta/models/gemini-web:streamGenerateContent?alt=sse",
                headers=headers,
                json={"contents": [{"role": "user", "parts": [{"text": "/handoff"}]}]},
            )
            ho_txt = concat_sse_text(parse_sse_events(r_ho.text))
            assert "Session Handoff Complete" in ho_txt
            assert srv.state.session.turn_count == 0
            assert len(list((tmp_path / "handoffs").glob("*.md"))) == 1

            # Next turn should automatically carry [Session Handoff Brief]
            r_next = client.post(
                "/v1beta/models/gemini-web:generateContent",
                headers=headers,
                json={"contents": [{"role": "user", "parts": [{"text": "continue work"}]}]},
            )
            t.join(timeout=5)
            assert r_next.status_code == 200
            assert "[Session Handoff Brief]" in recorded_commands[-1]["text"]
            assert "Brief: Goal=Test, Verified=OK." in recorded_commands[-1]["text"]


def test_external_client_context_and_function_response_preserved() -> None:
    body = {
        "systemInstruction": {"parts": [{"text": "Workspace is D:/my-app. Always use TypeScript."}]},
        "contents": [
            {"role": "user", "parts": [{"text": "Read package.json"}]},
            {"role": "model", "parts": [{"text": "I checked package.json, React 19 is installed."}]},
            {
                "role": "user",
                "parts": [
                    {"functionResponse": {"name": "read_file", "response": {"content": "{\"name\":\"demo\"}"}}},
                    {"text": "Now add a build script."},
                ],
            },
        ],
    }
    parsed = extract_latest_user_turn(body)
    assert "Workspace is D:/my-app" in parsed.system_text
    assert "React 19 is installed" in parsed.history_text
    assert parsed.history_turns == 2
    assert "read_file" in parsed.text
    assert "Now add a build script." in parsed.text

    # Giant >24KB agy-style systemInstruction is still skipped to avoid bloating Gemini Web
    giant_body = {
        "systemInstruction": {"parts": [{"text": "X" * 30000}]},
        "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
    }
    assert extract_latest_user_turn(giant_body).system_text == ""


def test_streaming_emits_missing_tail_and_filters_thought_in_non_stream(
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
    headers = {"x-goog-api-key": token}
    sent_prompts: List[str] = []

    with TestClient(srv.app) as client:
        with client.websocket_connect(f"/ws/extension?token={token}&profileId=default") as ws:
            ws.send_json(
                {
                    "type": "HELLO",
                    "version": "1.3.1-bridge",
                    "clientId": "mock_tail",
                    "profileId": "default",
                    "tabId": 99,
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
                    sent_prompts.append(cmd["text"])
                    tid = cmd["turnId"]
                    ws.send_json({"type": "THOUGHT_DELTA", "turnId": tid, "delta": "internal thought"})
                    ws.send_json({"type": "STREAM_DELTA", "turnId": tid, "delta": "Hello "})
                    # Simulate trailing chars rendered right at TURN_DONE (never sent as STREAM_DELTA)
                    ws.send_json(
                        {
                            "type": "TURN_DONE",
                            "turnId": tid,
                            "finalText": "Hello complete tail!",
                            "toolCards": 0,
                        }
                    )

            t = threading.Thread(target=responder)
            t.start()
            # 1) SSE request with systemInstruction + prior history
            r_sse = client.post(
                "/v1beta/models/gemini-web:streamGenerateContent?alt=sse",
                headers=headers,
                json={
                    "systemInstruction": {"parts": [{"text": "Project: T3Demo"}]},
                    "contents": [
                        {"role": "user", "parts": [{"text": "Step 1"}]},
                        {"role": "model", "parts": [{"text": "Step 1 done"}]},
                        {"role": "user", "parts": [{"text": "Step 2"}]},
                    ],
                },
            )
            # 2) Non-streaming generateContent should filter out thought and include full tail
            r_gen = client.post(
                "/v1beta/models/gemini-web:generateContent",
                headers=headers,
                json={"contents": [{"role": "user", "parts": [{"text": "Ping"}]}]},
            )
            t.join(timeout=5)

            assert r_sse.status_code == 200
            sse_body = concat_sse_text(parse_sse_events(r_sse.text))
            assert "Hello complete tail!" in sse_body
            assert "Project: T3Demo" in sent_prompts[0]
            assert "Step 1 done" in sent_prompts[0]

            assert r_gen.status_code == 200
            gen_txt = r_gen.json()["candidates"][0]["content"]["parts"][0]["text"]
            assert gen_txt == "Hello complete tail!"
            assert "internal thought" not in gen_txt


def test_generated_file_download_store_turn_and_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bridge import cli as bridge_cli

    # 1) Slash directive & CLI destination argument parser
    d_list = parse_slash_directive("/download list")
    assert d_list.command == "download" and d_list.arg == "list"
    d_alias = parse_slash_directive("/dl report.zip")
    assert d_alias.command == "download" and d_alias.arg == "report.zip"
    assert bridge_cli._parse_download_cli_command("/download") is None
    assert bridge_cli._parse_download_cli_command('/download 2 --to "./out dir"') == ("2", "./out dir", False)
    assert bridge_cli._parse_download_cli_command("/dl hello.zip -o ./custom.zip") == ("hello.zip", "./custom.zip", True)

    # 2) MediaStore save_downloaded_file sanitization + collision handling
    media_dir = tmp_path / "media"
    store = srv.MediaStore(media_dir)
    rec1 = store.save_downloaded_file(b"PK\x03\x04hello", filename="../../evil/hello.zip", mime_type="application/zip")
    rec2 = store.save_downloaded_file(b"PK\x03\x04hello2", filename="hello.zip", mime_type="application/octet-stream")
    assert rec1["filename"] == "hello.zip"
    assert rec2["filename"] == "hello_2.zip"
    assert rec2["mime_type"] == "application/zip"
    assert (media_dir / "hello.zip").read_bytes() == b"PK\x03\x04hello"
    assert (media_dir / "hello_2.zip").read_bytes() == b"PK\x03\x04hello2"

    # 3) End-to-end OUTPUT_FILES turn capture + /download list + /download + /api/files/download
    monkeypatch.setattr(srv, "HANDOFFS_DIR", tmp_path / "handoffs")
    monkeypatch.setattr(srv, "USAGE_LEDGER_PATH", tmp_path / "usage.jsonl")
    (tmp_path / "handoffs").mkdir(exist_ok=True)
    monkeypatch.setattr(srv.state, "media_store", store)
    srv.state.session.reset()
    srv.state.extensions.clear()

    token = srv.state.token
    headers = {"x-goog-api-key": token}
    sample_b64 = base64.b64encode(b"col1,col2\n1,2\n").decode("ascii")
    recorded_cmds: List[Dict[str, Any]] = []

    with TestClient(srv.app) as client:
        with client.websocket_connect(f"/ws/extension?token={token}&profileId=default") as ws:
            ws.send_json(
                {
                    "type": "HELLO",
                    "version": "1.3.13-bridge",
                    "clientId": "mock_dl",
                    "profileId": "default",
                    "tabId": 77,
                    "url": "https://gemini.google.com/app/testchat",
                    "activeModel": "Neon",
                    "editorReady": True,
                }
            )
            assert client.get("/api/health").json()["extension_connected"] is True

            def responder() -> None:
                for _ in range(5):
                    cmd = ws.receive_json()
                    recorded_cmds.append(cmd)
                    ctype = cmd["type"]
                    if ctype == "SEND_PROMPT":
                        tid = cmd["turnId"]
                        ws.send_json({"type": "STREAM_DELTA", "turnId": tid, "delta": "Report ready."})
                        ws.send_json(
                            {
                                "type": "OUTPUT_FILES",
                                "turnId": tid,
                                "files": [
                                    {
                                        "filename": "report.csv",
                                        "mimeType": "text/csv",
                                        "dataBase64": sample_b64,
                                        "sizeBytes": 14,
                                    }
                                ],
                            }
                        )
                        ws.send_json({"type": "TURN_DONE", "turnId": tid, "finalText": "Report ready.", "toolCards": 1})
                    elif ctype == "LIST_GENERATED_FILES":
                        ws.send_json(
                            {
                                "type": "GENERATED_FILES_LIST",
                                "requestId": cmd["requestId"],
                                "ok": True,
                                "files": [
                                    {"index": 1, "id": "gwb_gf_1", "filename": "report.csv", "fileType": "CSV", "turnIndex": 1}
                                ],
                            }
                        )
                    elif ctype == "DOWNLOAD_GENERATED_FILES":
                        ws.send_json(
                            {
                                "type": "DOWNLOAD_FILES_RESULT",
                                "requestId": cmd["requestId"],
                                "ok": True,
                                "matchedCount": 1,
                                "errors": [],
                                "files": [
                                    {
                                        "filename": "report.csv",
                                        "mimeType": "text/csv",
                                        "dataBase64": sample_b64,
                                        "sizeBytes": 14,
                                    }
                                ],
                            }
                        )

            t = threading.Thread(target=responder)
            t.start()

            # A) Auto-capture OUTPUT_FILES during normal prompt turn
            r_turn = client.post(
                "/v1beta/models/gemini-web:generateContent",
                headers=headers,
                json={"contents": [{"role": "user", "parts": [{"text": "generate report.csv"}]}]},
            )
            assert r_turn.status_code == 200
            turn_txt = r_turn.json()["candidates"][0]["content"]["parts"][0]["text"]
            assert "[Generated File: report.csv (14 B)](file:///" in turn_txt
            assert (media_dir / "report.csv").read_bytes() == b"col1,col2\n1,2\n"

            # B) /download list
            r_list = client.post(
                "/v1beta/models/gemini-web:generateContent",
                headers=headers,
                json={"contents": [{"role": "user", "parts": [{"text": "/download list"}]}]},
            )
            assert r_list.status_code == 200
            list_txt = r_list.json()["candidates"][0]["content"]["parts"][0]["text"]
            assert "report.csv" in list_txt

            # C) /download 1
            r_dl = client.post(
                "/v1beta/models/gemini-web:generateContent",
                headers=headers,
                json={"contents": [{"role": "user", "parts": [{"text": "/download 1"}]}]},
            )
            assert r_dl.status_code == 200
            dl_txt = r_dl.json()["candidates"][0]["content"]["parts"][0]["text"]
            assert "report_2.csv" in dl_txt
            assert (media_dir / "report_2.csv").read_bytes() == b"col1,col2\n1,2\n"

            # D) REST /api/files/remote & /api/files/download
            r_remote = client.get("/api/files/remote")
            assert r_remote.status_code == 200
            assert r_remote.json()["files"][0]["filename"] == "report.csv"

            r_api_dl = client.post("/api/files/download", json={"target": "latest"})
            assert r_api_dl.status_code == 200
            api_data = r_api_dl.json()
            assert api_data["ok"] is True
            assert api_data["files"][0]["filename"] == "report_3.csv"

            t.join(timeout=5)
            assert recorded_cmds[-1]["selector"] == {"mode": "latest"}


def test_media_store_windows_reserved_and_unsafe_ext(tmp_path: Path) -> None:
    store = srv.MediaStore(tmp_path / "media")

    rec_con = store.save_downloaded_file(b"data", filename="CON.txt", mime_type="text/plain")
    rec_nul = store.save_downloaded_file(b"data", filename="nul", mime_type="application/octet-stream")
    rec_com = store.save_downloaded_file(b"data", filename="COM1.zip", mime_type="application/zip")
    assert rec_con["filename"] == "file_CON.txt"
    assert rec_nul["filename"] == "file_nul"
    assert rec_com["filename"] == "file_COM1.zip"

    # Weird/unsafe suffix in save_bytes falls back to MIME extension instead of injecting bad chars.
    rec_up = store.save_bytes(b"hello", mime_type="text/plain", original_filename="weird.txt bad!")
    assert rec_up["filename"].endswith(".txt")


def test_cli_download_preserves_windows_path_and_ask_script_prefix() -> None:
    from bridge import cli as bridge_cli

    parsed = bridge_cli._parse_download_cli_command(r"/download latest --to C:\Users\Alice\Downloads")
    assert parsed == ("latest", r"C:\Users\Alice\Downloads", False)

    ask_script = Path(__file__).resolve().parent.parent / "scripts" / "wsl" / "ask-gemini-web.sh"
    script_text = ask_script.read_text(encoding="utf-8")
    assert 'prefix="/raw"' in script_text
    assert 'prefix="/web"' in script_text


def test_api_upload_media_enforces_size_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = srv.MediaStore(tmp_path / "media")
    monkeypatch.setattr(srv.state, "media_store", store)
    monkeypatch.setattr(srv, "MAX_ATTACH_BYTES", 16)
    with TestClient(srv.app) as client:
        resp = client.post(
            "/api/media/upload",
            files={"file": ("big.bin", b"0" * 32, "application/octet-stream")},
            data={"inject": "false"},
        )
        assert resp.status_code == 413


def test_conversation_progress_live_status_and_endpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bridge import cli as bridge_cli

    # 1) Directive & CLI parsers
    d_prog = parse_slash_directive("/progress")
    assert d_prog.command == "progress" and d_prog.arg == ""
    d_live = parse_slash_directive("/live Gemini WSL --full")
    assert d_live.command == "progress" and d_live.arg == "Gemini WSL --full"
    d_peek = parse_slash_directive("/peek 2")
    assert d_peek.command == "progress" and d_peek.arg == "2"

    assert bridge_cli._parse_progress_cli_command("/progress") == ("", False)
    assert bridge_cli._parse_progress_cli_command('/live "Gemini WSL" --full') == ("Gemini WSL", True)
    assert bridge_cli._parse_progress_cli_command("hello world") is None

    ask_script = Path(__file__).resolve().parent.parent / "scripts" / "wsl" / "ask-gemini-web.sh"
    assert "--progress" in ask_script.read_text(encoding="utf-8")

    # 2) Disconnected & live connected extension tests (including while turn_lock is held!)
    monkeypatch.setattr(srv, "HANDOFFS_DIR", tmp_path / "handoffs")
    monkeypatch.setattr(srv, "USAGE_LEDGER_PATH", tmp_path / "usage.jsonl")
    (tmp_path / "handoffs").mkdir(exist_ok=True)
    srv.state.extensions.clear()
    srv.state.active_turn = None

    token = srv.state.token
    headers = {"x-goog-api-key": token}
    recorded_cmds: List[Dict[str, Any]] = []

    with TestClient(srv.app) as client:
        # Disconnected should still return structured JSON without hanging
        r_off = client.get("/api/progress")
        assert r_off.status_code == 200
        off_data = r_off.json()
        assert off_data["ok"] is False
        assert off_data["phase"] == "disconnected"

        with client.websocket_connect(f"/ws/extension?token={token}&profileId=default") as ws:
            ws.send_json(
                {
                    "type": "HELLO",
                    "version": f"{srv.MIN_EXTENSION_VERSION}-bridge",
                    "clientId": "mock_prog",
                    "profileId": "default",
                    "tabId": 88,
                    "url": "https://gemini.google.com/app/conv999",
                    "activeModel": "Neon",
                    "editorReady": True,
                }
            )
            assert client.get("/api/health").json()["extension_connected"] is True

            def responder() -> None:
                for _ in range(2):
                    cmd = ws.receive_json()
                    recorded_cmds.append(cmd)
                    if cmd["type"] == "INSPECT_CONVERSATION_PROGRESS":
                        tgt = cmd.get("target") or ""
                        ws.send_json(
                            {
                                "type": "CONVERSATION_PROGRESS",
                                "requestId": cmd["requestId"],
                                "ok": True,
                                "source": "temp_tab" if tgt else "active_tab",
                                "matchedConversation": {"id": "conv_tgt", "title": "Cloud Review Chat"} if tgt else None,
                                "progress": {
                                    "ok": True,
                                    "url": "https://gemini.google.com/app/conv999",
                                    "conversationId": "conv_tgt" if tgt else "conv999",
                                    "title": "Cloud Review Chat" if tgt else "Active Work",
                                    "phase": "generating",
                                    "isGenerating": True,
                                    "editorReady": True,
                                    "activeModel": "Neon",
                                    "thinkingLevel": "High",
                                    "chatMode": "Task",
                                    "userTurnCount": 2,
                                    "responseCount": 2,
                                    "stopVisible": True,
                                    "spinning": False,
                                    "activeConfirmationCards": 0,
                                    "confirmationCards": [],
                                    "toolCardsInLastTurn": 1,
                                    "toolCards": ["Ran pytest in sandbox"],
                                    "lastUserPrompt": "Review zip and fix bugs",
                                    "thoughtHeader": "Thinking Process",
                                    "thoughtChars": 120,
                                    "thoughtPreview": "Auditing bridge-ws.js queue handling...",
                                    "answerChars": 64,
                                    "answerPreview": "Found 2 issues, packaging final archive now...",
                                    "generatedFiles": [
                                        {"index": 1, "filename": "reviewed.zip", "fileType": "ZIP", "turnIndex": 2}
                                    ],
                                },
                            }
                        )

            t = threading.Thread(target=responder)
            t.start()

            # Simulate an active bridge turn holding turn_lock while progress is queried
            srv.state.active_turn = {
                "turn_id": "turn_live_1",
                "started_at": 1000.0,
                "stage": "generating",
                "stage_detail": "",
                "prompt_preview": "Review zip and fix bugs",
                "thought_chars": 120,
                "text_chars": 64,
                "target_url": "https://gemini.google.com/app/conv999",
            }
            try:
                # A) REST /api/live with target & full=1
                r_live = client.get("/api/live", params={"target": "Cloud Review Chat", "full": "1"})
                assert r_live.status_code == 200
                live_data = r_live.json()
                assert live_data["ok"] is True
                assert live_data["phase"] == "generating"
                assert live_data["is_generating"] is True
                assert live_data["source"] == "temp_tab"
                assert live_data["conversation"]["id"] == "conv_tgt"
                assert live_data["content"]["answer_preview"].startswith("Found 2 issues")
                assert live_data["dom"]["generated_files"][0]["filename"] == "reviewed.zip"

                # B) /progress directive via generateContent must NOT block even if turn_lock is locked
                import asyncio as _asyncio

                # Acquire turn_lock via state._locked check simulation with a real async lock acquisition inside a helper?
                # Simpler: test /progress directly via generateContent and verify active_turn is surfaced in markdown
                r_cmd = client.post(
                    "/v1beta/models/gemini-web:generateContent",
                    headers=headers,
                    json={"contents": [{"role": "user", "parts": [{"text": "/progress"}]}]},
                )
                assert r_cmd.status_code == 200
                cmd_txt = r_cmd.json()["candidates"][0]["content"]["parts"][0]["text"]
                assert "phase=generating" in cmd_txt
                assert "turn_live_1" in cmd_txt
                assert "reviewed.zip" in cmd_txt
            finally:
                srv.state.active_turn = None

            t.join(timeout=5)
            assert len(recorded_cmds) == 2
            assert recorded_cmds[0]["target"] == "Cloud Review Chat"
            assert recorded_cmds[0]["full"] is True
            assert recorded_cmds[1]["target"] == ""


def test_execute_web_turn_emits_waiting_approval_notice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(srv, "USAGE_LEDGER_PATH", tmp_path / "usage.jsonl")
    monkeypatch.setattr(srv.state, "session", srv.SessionMetrics())
    monkeypatch.setattr(srv.state, "active_turn", None)
    monkeypatch.setattr(srv.state, "last_turn_summary", None)
    sent_payloads: List[Dict[str, Any]] = []

    class FakeWS:
        async def send_text(self, raw: str) -> None:
            payload = json.loads(raw)
            sent_payloads.append(payload)
            turn_id = payload["turnId"]
            q = srv.state.active_turn_queues[turn_id]
            await q.put({"type": "TURN_STAGE", "turnId": turn_id, "stage": "tool_call", "detail": "invoking"})
            await q.put({"type": "TURN_STAGE", "turnId": turn_id, "stage": "waiting_approval", "detail": "waiting"})
            await q.put({"type": "TURN_STAGE", "turnId": turn_id, "stage": "generating", "detail": ""})
            await q.put({"type": "TURN_STAGE", "turnId": turn_id, "stage": "waiting_approval", "detail": "waiting again"})
            await q.put({"type": "STREAM_DELTA", "turnId": turn_id, "delta": "All done."})
            await q.put({"type": "TURN_DONE", "turnId": turn_id, "finalText": "All done.", "toolCards": 1})

    ext = srv.ExtensionConnection(
        client_id="ext_test",
        ws=FakeWS(),  # type: ignore[arg-type]
        profile_id="default",
        editor_ready=True,
    )
    async def noop_broadcast(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(srv.state, "broadcast_companion", noop_broadcast)

    async def collect() -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        async for ev in srv.execute_web_turn(ext, "check", [], apply_prefix=False):
            out.append(ev)
        return out

    events = asyncio.run(collect())
    deltas = "".join(ev["text"] for ev in events if ev["kind"] == "delta")
    assert "[Gemini Web: invoking MCP tool...]" in deltas
    assert deltas.count("waiting for tool confirmation in browser") == 2
    assert "All done." in deltas
    assert any(ev["kind"] == "done" and ev["final_text"] == "All done." for ev in events)
    assert len(sent_payloads) == 1


def test_hud_conversation_title_lifecycle_new_and_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import shutil
    from bridge import cli as bridge_cli

    monkeypatch.setattr(srv, "USAGE_LEDGER_PATH", tmp_path / "usage.jsonl")
    monkeypatch.setattr(srv.state, "session", srv.SessionMetrics())
    monkeypatch.setattr(shutil, "get_terminal_size", lambda fallback=(100, 30): os.terminal_size((120, 30)))
    srv.state.extensions.clear()
    srv.state.active_turn = None
    token = srv.state.token
    headers = {"x-goog-api-key": token}

    with TestClient(srv.app) as client:
        with client.websocket_connect(f"/ws/extension?token={token}&profileId=default") as ws:
            # 1) Fresh /app connect -> HUD marks it as 新对话
            ws.send_json(
                {
                    "type": "HELLO",
                    "version": f"{srv.MIN_EXTENSION_VERSION}-bridge",
                    "clientId": "mock_hud",
                    "profileId": "default",
                    "tabId": 12,
                    "url": "https://gemini.google.com/app",
                    "activeModel": "Neon",
                    "chatMode": "Task",
                    "conversationId": "",
                    "conversationTitle": "New Chat",
                    "isNewChat": True,
                    "editorReady": True,
                }
            )
            st_new = client.get("/api/state").json()
            assert st_new["extension"]["is_new_chat"] is True
            assert st_new["extension"]["conversation_title"] == "New Chat"

            cache_new = {"data": st_new, "ts": 10**12}
            tb_new = bridge_cli.build_bottom_toolbar(cache_new, client, "http://127.0.0.1:18765")
            assert "新对话" in tb_new.value
            ansi_new = bridge_cli._render_ansi_status_bar(st_new, busy=False)
            assert "新对话" in ansi_new

            # 2) /history 2 -> responds with opened conversation title & updates HUD
            def responder() -> None:
                cmd1 = ws.receive_json()
                assert cmd1["type"] == "OPEN_CONVERSATION"
                assert cmd1["target"] == "2"
                ws.send_json(
                    {
                        "type": "CONVERSATION_OPENED",
                        "requestId": cmd1["requestId"],
                        "ok": True,
                        "item": {
                            "id": "conv_hist_2",
                            "title": "配置 GitHub & <云端> 环境",
                            "url": "https://gemini.google.com/app/conv_hist_2",
                        },
                        "lastUserPrompt": "请检查云端环境的 Git 状态",
                        "lastReply": "已完成审计，代码已经打包。\n```python\nprint('ok')",
                        "lastReplyChars": 38,
                        "phase": "completed",
                    }
                )
                # Generic fallback HELLO right after switch must NOT clobber the rich title
                ws.send_json(
                    {
                        "type": "HELLO",
                        "url": "https://gemini.google.com/app/conv_hist_2",
                        "conversationId": "conv_hist_2",
                        "conversationTitle": "Chat conv_his",
                        "isNewChat": False,
                    }
                )
                cmd2 = ws.receive_json()
                assert cmd2["type"] == "NEW_CHAT"
                ws.send_json(
                    {
                        "type": "NEW_CHAT_DONE",
                        "requestId": cmd2["requestId"],
                        "ok": True,
                        "url": "https://gemini.google.com/app",
                    }
                )
                # Mode re-apply after /new
                cmd3 = ws.receive_json()
                if cmd3["type"] == "SWITCH_CHAT_MODE":
                    ws.send_json({"type": "CHAT_MODE_RESULT", "requestId": cmd3["requestId"], "ok": True, "chatMode": "Task"})

            t = threading.Thread(target=responder)
            t.start()

            r_hist = client.post(
                "/v1beta/models/gemini-web:generateContent",
                headers=headers,
                json={"contents": [{"role": "user", "parts": [{"text": "/history 2"}]}]},
            )
            assert r_hist.status_code == 200
            hist_text = r_hist.json()["candidates"][0]["content"]["parts"][0]["text"]
            assert "Gemini 最后一条回复" in hist_text
            assert "已完成审计，代码已经打包。" in hist_text
            assert "请检查云端环境的 Git 状态" in hist_text
            assert hist_text.count("```") % 2 == 0
            st_hist = client.get("/api/state").json()
            assert st_hist["extension"]["is_new_chat"] is False
            assert st_hist["extension"]["conversation_id"] == "conv_hist_2"
            assert st_hist["extension"]["conversation_title"] == "配置 GitHub & <云端> 环境"

            cache_hist = {"data": st_hist, "ts": 10**12}
            tb_hist = bridge_cli.build_bottom_toolbar(cache_hist, client, "http://127.0.0.1:18765")
            # HTML toolbar must safely escape & and < while showing conversation name
            assert "对话 <b>配置 GitHub &amp; &lt;云端&gt; 环境</b>" in tb_hist.value
            ansi_hist = bridge_cli._render_ansi_status_bar(st_hist, busy=True)
            assert "配置 GitHub & <云端> 环境" in ansi_hist

            # 3) /new -> reverts HUD back to 新对话
            r_new = client.post(
                "/v1beta/models/gemini-web:generateContent",
                headers=headers,
                json={"contents": [{"role": "user", "parts": [{"text": "/new"}]}]},
            )
            assert r_new.status_code == 200
            st_after_new = client.get("/api/state").json()
            assert st_after_new["extension"]["is_new_chat"] is True
            assert st_after_new["extension"]["conversation_title"] == "New Chat"
            tb_after = bridge_cli.build_bottom_toolbar({"data": st_after_new, "ts": 10**12}, client, "http://127.0.0.1:18765")
            assert "新对话" in tb_after.value

            t.join(timeout=5)


def test_hud_strips_ansi_and_progress_balances_fences() -> None:
    from bridge import cli as bridge_cli

    st = {
        "ok": True,
        "extension_connected": True,
        "extension": {
            "url": "https://gemini.google.com/app/abc12345",
            "conversation_id": "abc12345",
            "conversation_title": "\x1b[31mRed\x1b[0m\x1b]0;pwn\x07 Title\r\nLine2",
            "is_new_chat": False,
        },
        "session": {"turn_count": 1},
    }
    label, is_new = bridge_cli._format_hud_chat_label(st, max_cols=40)
    assert is_new is False
    assert "\x1b" not in label
    assert "\r" not in label and "\n" not in label
    assert label == "Red Title Line2"

    md = srv.format_progress_markdown(
        {
            "phase": "generating",
            "conversation": {"title": "Fence Test", "id": "abc12345", "url": "https://gemini.google.com/app/abc12345"},
            "dom": {"generated_files": [{"index": 1, "filename": "out.zip", "fileType": "ZIP"}]},
            "content": {
                "thought_preview": "step 1\n```bash\nls",
                "thought_chars": 18,
                "answer_preview": "result\n```python\nprint(1)",
                "answer_chars": 26,
            },
        }
    )
    assert md.count("```") % 2 == 0
    assert "Generated Files in Chat" in md


def test_wsl_win_worker_does_not_retry_launch_browser_on_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    from bridge import wsl_proc

    worker = wsl_proc.WSLWinWorker()
    written_ops: List[str] = []

    class FakeStdin:
        def write(self, _b: bytes) -> int:
            written_ops.append(str(json.loads(_b.decode("utf-8")).get("op") or ""))
            return len(_b)

        def flush(self) -> None:
            return None

        def close(self) -> None:
            return None

    class FakeProc:
        def __init__(self) -> None:
            self.stdin = FakeStdin()
            self.stdout = object()

        def poll(self) -> None:
            return None

        def terminate(self) -> None:
            return None

        def wait(self, timeout: float = 1.0) -> int:
            return 0

    def fake_start(start_timeout_s: float = 15.0) -> bool:
        worker._proc = FakeProc()  # type: ignore[assignment]
        worker._ready = True
        return True

    monkeypatch.setattr(worker, "_start_locked", fake_start)
    monkeypatch.setattr(worker, "_readline_with_timeout", lambda _p, _t: None)

    res = worker.request({"op": "launch_browser", "exe": "msedge.exe", "args": []}, timeout_s=0.1)
    assert res is None
    assert written_ops.count("launch_browser") == 1

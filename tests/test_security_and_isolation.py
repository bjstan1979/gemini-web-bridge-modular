"""Core security, origin protection, and multi-profile isolation tests."""
import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from bridge import server


def test_get_active_extension_never_falls_back_to_another_account(monkeypatch):
    other = SimpleNamespace(profile_id="other", editor_ready=True, url="https://gemini.google.com/app", last_seen=9)
    selected = SimpleNamespace(profile_id="work", editor_ready=False, url="", last_seen=1)
    monkeypatch.setattr(server.state, "config", {"profiles": {"active": "work"}})
    monkeypatch.setattr(server.state, "extensions", {"other": other})
    assert server.state.get_active_extension() is None
    server.state.extensions["work"] = selected
    assert server.state.get_active_extension() is selected


def test_busy_account_switch_and_untrusted_browser_origins_blocked(monkeypatch):
    config = {"port": 18765, "profiles": {"active": "default", "items": {"default": {}, "work": {}}}}
    monkeypatch.setattr(server.state, "config", config)
    monkeypatch.setattr(server.state, "turn_lock", SimpleNamespace(locked=lambda: True))
    with TestClient(server.app) as client:
        # Account switch no longer exists.
        r = client.post("/api/profiles/switch", json={"id": "work", "launch": False})
        assert r.status_code == 404
        assert config["profiles"]["active"] == "default"

        # Untrusted Origin blocked with 403 on /api/*
        r = client.post(
            "/api/profiles/switch",
            headers={"origin": "https://untrusted.example"},
            json={"id": "work", "launch": False},
        )
        assert r.status_code == 403

        # Trusted Companion UI origin passes Origin check, then the removed route is 404.
        r = client.post(
            "/api/profiles/switch",
            headers={"origin": "http://127.0.0.1:18765"},
            json={"id": "work", "launch": False},
        )
        assert r.status_code == 404

        # Untrusted Origin blocked on /ws/companion
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/ws/companion", headers={"origin": "https://untrusted.example"}):
                pass


def test_profile_switch_resets_session_metrics(monkeypatch, tmp_path):
    config = {"port": 18765, "profiles": {"active": "default", "items": {"default": {}, "work": {}}}}
    monkeypatch.setattr(server.state, "config", config)
    monkeypatch.setattr(server.state, "turn_lock", asyncio.Lock())
    monkeypatch.setattr(server, "PROFILES_DIR", tmp_path)
    monkeypatch.setattr(server, "save_config", lambda cfg: None)
    monkeypatch.setattr(server.state, "broadcast_companion", AsyncMock())
    server.state.session = server.SessionMetrics()
    server.state.session.pending_handoff_brief = "sensitive brief from default"
    server.state.session.last_failed_prompt = "secret prompt"
    server.state.session.turn_count = 5

    with TestClient(server.app) as client:
        r = client.post("/api/profiles/switch", json={"id": "work", "launch": False})
        assert r.status_code == 404
        assert config["profiles"]["active"] == "default"
        assert server.state.session.pending_handoff_brief == "sensitive brief from default"
        assert server.state.session.last_failed_prompt == "secret prompt"
        assert server.state.session.turn_count == 5


def test_failed_new_chat_stops_before_sending_prompt(monkeypatch):
    ext = SimpleNamespace(profile_id="work", editor_ready=True, url="https://gemini.google.com/app", last_seen=1)
    monkeypatch.setattr(server.state, "config", {"profiles": {"active": "work"}})
    monkeypatch.setattr(server.state, "extensions", {"work": ext})
    monkeypatch.setattr(server.state, "turn_lock", asyncio.Lock())
    sender = AsyncMock(return_value={"type": "NEW_CHAT_DONE", "ok": False, "error": "New chat button not found."})
    monkeypatch.setattr(server.state, "send_ext_request", sender)
    called_execute = []

    async def fake_execute(*_args, **_kwargs):
        called_execute.append(True)
        yield {"kind": "done"}

    monkeypatch.setattr(server, "execute_web_turn", fake_execute)
    body = {"contents": [{"role": "user", "parts": [{"text": "/new hello"}]}]}

    async def collect():
        return [x async for x in server.stream_turn_chunks(body, "gemini-web")]

    chunks = asyncio.run(collect())
    assert any("Failed to open new chat" in str(c) for c in chunks)
    assert sender.await_count == 1
    assert called_execute == []


def test_cors_allow_origins_follow_startup_configured_port(tmp_path):
    (tmp_path / "config.json").write_text(json.dumps({"port": 20000}), encoding="utf-8")
    env = os.environ.copy()
    env["GEMINI_BRIDGE_ROOT"] = str(tmp_path)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    code = (
        "from fastapi.testclient import TestClient\n"
        "from bridge.server import app\n"
        "c=TestClient(app)\n"
        "for o in ('http://127.0.0.1:20000','http://127.0.0.1:18765'):\n"
        "    r=c.get('/api/health', headers={'Origin':o})\n"
        "    print(r.status_code, r.headers.get('access-control-allow-origin'))\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True
    ).stdout
    assert "200 http://127.0.0.1:20000" in out
    assert "403 None" in out


def test_media_store_follows_startup_configured_port(tmp_path):
    (tmp_path / "config.json").write_text(json.dumps({"port": 20000}), encoding="utf-8")
    env = os.environ.copy()
    env["GEMINI_BRIDGE_ROOT"] = str(tmp_path)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    code = "from bridge.server import state; print(state.media_store.base_http_url)"
    out = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True
    ).stdout.strip()
    assert out == "http://127.0.0.1:20000"


def test_small_final_text_reflow_is_reconciled_by_server(monkeypatch):
    ext = SimpleNamespace(
        profile_id="default",
        editor_ready=True,
        url="https://gemini.google.com/app",
        last_seen=1,
        active_model="Neon",
        ws=SimpleNamespace(send_text=AsyncMock()),
    )
    monkeypatch.setattr(server.state, "config", {"profiles": {"active": "default"}, "stream": {"turn_timeout_s": 10}})
    monkeypatch.setattr(server.state, "broadcast_companion", AsyncMock())
    monkeypatch.setattr(server.state, "record_usage_event", lambda **_kw: None)

    async def fake_send_text(raw):
        msg = json.loads(raw)
        tid = msg["turnId"]
        q = server.state.active_turn_queues[tid]
        await q.put({"type": "STREAM_DELTA", "turnId": tid, "delta": "abc"})
        # Length diff is 5 (<= 8), previously bypassed server fallback
        await q.put({"type": "TURN_DONE", "turnId": tid, "finalText": "abd**e**", "toolCards": 0})

    ext.ws.send_text = fake_send_text

    async def collect():
        return [
            ev
            async for ev in server.execute_web_turn(
                ext, prompt_text="hi", images=[], apply_prefix=False, count_in_session=False
            )
        ]

    events = asyncio.run(collect())
    deltas = [e["text"] for e in events if e["kind"] == "delta"]
    assert deltas == ["abc", "d**e**"]

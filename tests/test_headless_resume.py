import asyncio
import json
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from bridge import cli as cli_mod
from bridge import server as server_mod
from bridge.slot_pool import SlotPool


class _DummySession:
    def __init__(self) -> None:
        self.turn_count = 0
        self.pending_handoff_brief = ""

    def reset(self) -> None:
        self.turn_count = 0


def test_slot_pool_persists_bindings_across_reap_lru_and_restart(tmp_path: Path):
    bindings_file = tmp_path / "session_bindings.json"
    pool = SlotPool(
        primary_lock=asyncio.Lock(),
        primary_session=_DummySession(),
        session_factory=_DummySession,
        max_slots=2,
        idle_ttl_s=60.0,
        bindings_path=bindings_file,
    )

    res_a = pool.reserve("agent-a")
    assert res_a.slot is not None and res_a.slot.slot_id == "slot_1"
    res_a.slot.tab_id = 101
    res_a.slot.conversation_id = "a1b2c3d4e5f67890"
    res_a.slot.url = "https://gemini.google.com/app/a1b2c3d4e5f67890"
    res_a.slot.conversation_title = "Design Review"
    res_a.slot.session.turn_count = 4

    assert pool.try_claim_for_reap(res_a.slot)
    assert pool.release_secondary_slot("slot_1", claimed=True) is not None
    assert "slot_1" not in pool.slots
    assert bindings_file.exists()

    res_a2 = pool.reserve("agent-a")
    assert res_a2.slot is not None and res_a2.needs_window is True and res_a2.needs_new_chat is False
    assert res_a2.slot.conversation_id == "a1b2c3d4e5f67890"
    assert res_a2.slot.url == "https://gemini.google.com/app/a1b2c3d4e5f67890"
    assert res_a2.slot.session.turn_count == 4
    res_a2.slot.tab_id = 102

    res_b = pool.reserve("agent-b")
    assert res_b.slot is not None and res_b.needs_new_chat is True and res_b.slot.url == ""
    res_b.slot.tab_id = 102
    res_b.slot.conversation_id = "1122334455667788"
    res_b.slot.url = "https://gemini.google.com/app/1122334455667788"

    res_a3 = pool.reserve("agent-a")
    assert res_a3.slot is not None and res_a3.needs_new_chat is False
    assert res_a3.slot.conversation_id == "a1b2c3d4e5f67890"

    pool_restarted = SlotPool(
        primary_lock=asyncio.Lock(),
        primary_session=_DummySession(),
        session_factory=_DummySession,
        max_slots=3,
        idle_ttl_s=60.0,
        bindings_path=bindings_file,
    )
    res_b_after = pool_restarted.reserve("agent-b")
    assert res_b_after.slot is not None and res_b_after.needs_new_chat is False
    assert res_b_after.slot.conversation_id == "1122334455667788"

    pool_restarted.forget_session("agent-a")
    assert pool_restarted.get_remembered_binding("agent-a") is None

    pool_restarted.purge_secondary_slots()
    assert pool_restarted.get_remembered_binding("agent-b") is None


def test_server_named_session_resume_and_header_resume(monkeypatch):
    client = TestClient(server_mod.app)
    token = server_mod.state.token
    active_profile = server_mod.state.active_profile_id()
    headers_base = {"x-goog-api-key": token}
    seen_cmds = []
    fresh_pool = SlotPool(
        primary_lock=server_mod.state.turn_lock,
        primary_session=server_mod.state.session,
        session_factory=server_mod.SessionMetrics,
        max_slots=3,
        idle_ttl_s=600.0,
    )
    monkeypatch.setattr(server_mod.state, "slot_pool", fresh_pool)

    with client.websocket_connect(f"/ws/extension?token={token}&profileId={active_profile}") as ws:
        ws.send_json(
            {
                "type": "HELLO",
                "url": "https://gemini.google.com/app/primary000000001",
                "conversationId": "primary000000001",
                "conversationTitle": "Primary Chat",
                "isNewChat": False,
                "editorReady": True,
                "activeModel": "Pro",
                "chatMode": "task",
            }
        )

        async def _fake_send_ext(ext, payload, timeout_s=30.0):
            seen_cmds.append(dict(payload))
            ptype = payload.get("type")
            if ptype == "ENSURE_SLOT_WINDOW":
                return {
                    "type": "SLOT_WINDOW_READY",
                    "ok": True,
                    "slotId": payload["slotId"],
                    "tabId": 777,
                    "windowId": 888,
                    "created": True,
                    "url": payload.get("targetUrl") or "https://gemini.google.com/app",
                }
            if ptype == "OPEN_CONVERSATION":
                if payload.get("target") == "missing-chat":
                    return {"type": "CONVERSATION_OPENED", "ok": False, "error": "Not found"}
                return {
                    "type": "CONVERSATION_OPENED",
                    "ok": True,
                    "item": {
                        "id": "abcdef0123456789",
                        "title": "Existing Agent Task",
                        "url": "https://gemini.google.com/app/abcdef0123456789",
                    },
                    "userTurnCount": 3,
                    "lastReply": "Previous answer",
                }
            return {"ok": True}

        async def _fake_exec_turn(ext, prompt, images, **kwargs):
            seen_cmds.append({"type": "SEND_PROMPT_STUB", "prompt": prompt, "slot": kwargs.get("slot").slot_id})
            yield {"kind": "delta", "text": "Resumed reply OK"}
            yield {"kind": "done"}

        monkeypatch.setattr(server_mod.state, "send_ext_request", _fake_send_ext)
        monkeypatch.setattr(server_mod, "execute_web_turn", _fake_exec_turn)

        r1 = client.post(
            "/v1beta/models/gemini-web:generateContent",
            headers={**headers_base, "X-Bridge-Session": "worker-1"},
            json={"contents": [{"role": "user", "parts": [{"text": "/resume abcdef0123456789"}]}]},
        )
        assert r1.status_code == 200
        open_cmds = [c for c in seen_cmds if c.get("type") == "OPEN_CONVERSATION"]
        assert len(open_cmds) == 1
        assert open_cmds[0].get("slotId") == "slot_1" and open_cmds[0].get("tabId") == 777
        assert server_mod.state.get_active_extension().conversation_id == "primary000000001"
        rem = server_mod.state.slot_pool.get_remembered_binding("worker-1")
        assert rem is not None and rem["conversation_id"] == "abcdef0123456789"

        seen_cmds.clear()
        r2 = client.post(
            "/v1beta/models/gemini-web:generateContent",
            headers={**headers_base, "X-Bridge-Session": "worker-1", "X-Bridge-Resume": "missing-chat"},
            json={"contents": [{"role": "user", "parts": [{"text": "do not send"}]}]},
        )
        assert r2.status_code == 200
        assert "Failed to resume conversation" in r2.json()["candidates"][0]["content"]["parts"][0]["text"]
        assert not any(c.get("type") == "SEND_PROMPT_STUB" for c in seen_cmds)

        seen_cmds.clear()
        r3 = client.post(
            "/v1beta/models/gemini-web:generateContent",
            headers={**headers_base, "X-Bridge-Session": "worker-1", "X-Bridge-Resume": "abcdef0123456789"},
            json={"contents": [{"role": "user", "parts": [{"text": "continue work"}]}]},
        )
        assert r3.status_code == 200
        assert "Resumed reply OK" in r3.json()["candidates"][0]["content"]["parts"][0]["text"]
        assert not any(c.get("type") == "OPEN_CONVERSATION" for c in seen_cmds)
        assert any(c.get("type") == "SEND_PROMPT_STUB" and c.get("slot") == "slot_1" for c in seen_cmds)


def test_cli_stream_plain_resume_header_json_meta_and_fail_fast(capsys):
    captured = []

    def _handler(request: httpx.Request) -> httpx.Response:
        captured.append((request.method, str(request.url), dict(request.headers)))
        if request.url.path == "/api/state":
            return httpx.Response(
                200,
                json={
                    "extension": {"conversation_id": "primary123456789", "url": "", "conversation_title": "Primary"},
                    "slots": {
                        "slots": [
                            {
                                "session_key": "agent-z",
                                "conversation_id": "abcdef0123456789",
                                "url": "https://gemini.google.com/app/abcdef0123456789",
                                "conversation_title": "Agent Z Chat",
                            }
                        ]
                    },
                },
            )
        if request.headers.get("x-bridge-resume") == "bad-id":
            frame = {"candidates": [{"content": {"parts": [{"text": "**Failed to resume conversation `bad-id`:** Not found"}]}}]}
            return httpx.Response(200, text=f"data: {json.dumps(frame)}\n\n")
        frame = {"candidates": [{"content": {"parts": [{"text": "All done"}]}}]}
        return httpx.Response(200, text=f"data: {json.dumps(frame)}\n\n")

    with httpx.Client(transport=httpx.MockTransport(_handler)) as client:
        rc_ok = cli_mod.stream_plain(
            client,
            "http://bridge.local",
            "tok",
            "continue",
            json_output=True,
            resume_target="abcdef0123456789",
            session_key="agent-z",
        )
        assert rc_ok == 0
        out_ok = json.loads(capsys.readouterr().out)
        assert out_ok["ok"] is True
        assert out_ok["conversation_id"] == "abcdef0123456789"
        assert out_ok["session_key"] == "agent-z"
        assert captured[0][2].get("x-bridge-resume") == "abcdef0123456789"

        rc_fail = cli_mod.stream_plain(
            client,
            "http://bridge.local",
            "tok",
            "continue",
            json_output=True,
            resume_target="bad-id",
            session_key="agent-z",
        )
        assert rc_fail == 1
        out_fail = json.loads(capsys.readouterr().out)
        assert out_fail["ok"] is False and out_fail["code"] == "resume_failed"

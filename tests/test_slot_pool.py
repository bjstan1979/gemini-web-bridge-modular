"""Unit and integration tests for the on-demand independent window SlotPool."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass

from bridge.slot_pool import SlotPool, normalize_session_key


@dataclass
class _FakeSession:
    turn_count: int = 0


def test_normalize_session_key_maps_default_aliases_to_empty() -> None:
    assert normalize_session_key(None) == ""
    assert normalize_session_key("") == ""
    assert normalize_session_key("default") == ""
    assert normalize_session_key("slot_0") == ""
    assert normalize_session_key("agent-a") == "agent-a"
    assert normalize_session_key("  research / 1  ") == "research-/-1"


def test_slot_pool_isolates_named_sessions_from_primary_slot() -> None:
    pool = SlotPool(
        primary_lock=asyncio.Lock(),
        primary_session=_FakeSession(turn_count=2),
        session_factory=_FakeSession,
        max_slots=3,
    )

    # Named session never hijacks interactive primary slot_0
    r_a = pool.reserve("agent-a")
    assert r_a.slot is not None
    assert r_a.slot.slot_id == "slot_1"
    assert r_a.needs_window is True
    assert r_a.needs_new_chat is False

    # Second concurrent named session allocates slot_2
    r_b = pool.reserve("agent-b")
    assert r_b.slot is not None
    assert r_b.slot.slot_id == "slot_2"
    assert r_b.needs_window is True

    # Default interactive caller still gets slot_0 cleanly
    r_def = pool.reserve(None)
    assert r_def.slot is pool.primary
    assert r_def.needs_window is False


def test_slot_pool_sticky_routing_and_lru_eviction_with_new_chat() -> None:
    async def _run() -> None:
        pool = SlotPool(
            primary_lock=asyncio.Lock(),
            primary_session=_FakeSession(),
            session_factory=_FakeSession,
            max_slots=3,
        )
        r1 = pool.reserve("agent-a")
        assert r1.slot is not None
        r1.slot.tab_id = 101
        r1.slot.window_id = 11
        r1.slot.last_used_at = 100.0

        r2 = pool.reserve("agent-b")
        assert r2.slot is not None
        r2.slot.tab_id = 102
        r2.slot.window_id = 12
        r2.slot.last_used_at = 200.0

        # Repeat request for agent-a sticks to slot_1 without recreating window
        r1_again = pool.reserve("agent-a")
        assert r1_again.slot is r1.slot
        assert r1_again.needs_window is False
        assert r1_again.needs_new_chat is False

        # While agent-a holds lock, duplicate request for agent-a reports busy
        async with r1.slot.lock:
            r1_busy = pool.reserve("agent-a")
            assert r1_busy.slot is None
            assert r1_busy.busy_reason == "session_busy:agent-a"

            # Meanwhile agent-c evicts idle slot_2 (agent-b) and forces needs_new_chat=True
            r3 = pool.reserve("agent-c")
            assert r3.slot is r2.slot
            assert r3.slot.session_key == "agent-c"
            assert r3.needs_new_chat is True

            # When both secondary slots are busy, agent-d sees pool_exhausted
            async with r3.slot.lock:
                r4 = pool.reserve("agent-d")
                assert r4.slot is None
                assert r4.busy_reason == "pool_exhausted:3"

    asyncio.run(_run())


def test_slot_pool_reclaims_only_idle_secondary_slots() -> None:
    async def _run() -> None:
        pool = SlotPool(
            primary_lock=asyncio.Lock(),
            primary_session=_FakeSession(),
            session_factory=_FakeSession,
            max_slots=3,
            idle_ttl_s=120.0,
        )
        r1 = pool.reserve("agent-old")
        assert r1.slot is not None
        r1.slot.last_used_at = 1000.0

        r2 = pool.reserve("agent-fresh")
        assert r2.slot is not None
        r2.slot.last_used_at = 1200.0

        # Primary slot_0 is never reclaimed even if old
        pool.primary.last_used_at = 1.0

        idle = pool.find_idle_secondary_slots(now=1250.0)
        assert [s.slot_id for s in idle] == ["slot_1"]

        # Busy slot is never reclaimed even if old
        async with r1.slot.lock:
            assert pool.find_idle_secondary_slots(now=2000.0) == [r2.slot]

        removed = pool.release_secondary_slot("slot_1")
        assert removed is r1.slot
        assert pool.get_slot("slot_1") is None
        assert pool.release_secondary_slot("slot_0") is None

    asyncio.run(_run())


def test_server_runs_two_named_headless_sessions_in_parallel(monkeypatch) -> None:
    """Two concurrent X-Bridge-Session callers must execute in parallel on separate slots."""
    import json
    import bridge.server as srv

    sent_ws_cmds: list[dict] = []

    class DummyWS:
        async def send_text(self, raw: str) -> None:
            msg = json.loads(raw)
            sent_ws_cmds.append(msg)
            mtype = msg.get("type")
            if mtype == "ENSURE_SLOT_WINDOW":
                req_id = msg["requestId"]
                slot_id = msg["slotId"]
                idx = int(slot_id.split("_")[1])
                fut = srv.state.pending_requests.get(req_id)
                if fut and not fut.done():
                    fut.set_result(
                        {
                            "type": "SLOT_WINDOW_READY",
                            "requestId": req_id,
                            "ok": True,
                            "slotId": slot_id,
                            "windowId": 500 + idx,
                            "tabId": 900 + idx,
                            "created": True,
                            "url": "https://gemini.google.com/app",
                        }
                    )
            elif mtype == "SEND_PROMPT":
                turn_id = msg["turnId"]
                prompt_text = msg["text"]
                tab_id = msg.get("tabId")

                async def _finish_soon() -> None:
                    await asyncio.sleep(0.08)
                    q = srv.state.active_turn_queues.get(turn_id)
                    if q is not None:
                        await q.put(
                            {
                                "type": "TURN_DONE",
                                "turnId": turn_id,
                                "finalText": f"reply({prompt_text},tab={tab_id})",
                                "conversationId": f"conv_{tab_id}",
                                "conversationTitle": f"Chat {tab_id}",
                            }
                        )

                asyncio.create_task(_finish_soon())

    async def _run() -> tuple[str, str]:
        ext = srv.ExtensionConnection(
            ws=DummyWS(),
            client_id="ext_pool_test",
            profile_id="default",
            url="https://gemini.google.com/app/main_conv",
            conversation_id="main_conv",
            conversation_title="Main Interactive Chat",
            is_new_chat=False,
        )
        monkeypatch.setattr(srv.state, "extensions", {"ext_pool_test": ext})
        monkeypatch.setattr(srv.state, "turn_lock", asyncio.Lock())
        monkeypatch.setattr(srv.state, "session", srv.SessionMetrics(turn_count=5))
        monkeypatch.setattr(
            srv.state,
            "slot_pool",
            SlotPool(
                primary_lock=srv.state.turn_lock,
                primary_session=srv.state.session,
                session_factory=srv.SessionMetrics,
                max_slots=3,
            ),
        )

        async def _consume(session_key: str, prompt: str) -> str:
            parts: list[str] = []
            async for chunk in srv.stream_turn_chunks(
                {"contents": [{"role": "user", "parts": [{"text": prompt}]}]},
                "gemini-web",
                session_key=session_key,
            ):
                for p in ((chunk.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []:
                    if isinstance(p, dict) and p.get("text") and not p.get("thought"):
                        parts.append(str(p["text"]))
            return "".join(parts)

        # Hold primary turn_lock to prove interactive CLI being busy does NOT block headless slots!
        async with srv.state.turn_lock:
            t0 = time.monotonic()
            out_a, out_b = await asyncio.gather(
                _consume("agent-a", "task-A"),
                _consume("agent-b", "task-B"),
            )
            elapsed = time.monotonic() - t0

        assert elapsed < 0.35, "both named sessions must run concurrently"
        # Primary interactive conversation metadata & turn count must remain completely untouched!
        assert ext.conversation_id == "main_conv"
        assert srv.state.session.turn_count == 5
        snap = srv.state.slot_pool.snapshot()
        assert snap["active_count"] == 3
        return out_a, out_b

    out_a, out_b = asyncio.run(_run())
    assert out_a == "reply(task-A,tab=901)"
    assert out_b == "reply(task-B,tab=902)"


def test_sdk_client_propagates_session_header() -> None:
    from bridge.sdk import GeminiBridgeClient

    cli = GeminiBridgeClient(base_url="http://127.0.0.1:18765", token="tok", session_id="agent-alpha")
    try:
        headers = cli._default_headers()
        assert headers["x-goog-api-key"] == "tok"
        assert headers["X-Bridge-Session"] == "agent-alpha"
    finally:
        cli.close()


def test_ws_extension_resolves_slot_window_ready_and_closed_messages() -> None:
    """Regression test: ws_extension must resolve SLOT_WINDOW_READY and SLOT_WINDOW_CLOSED RPC futures."""
    import threading
    from fastapi.testclient import TestClient
    from bridge import server as srv

    srv.state.extensions.clear()
    srv.state.pending_requests.clear()
    for sid in list(srv.state.slot_pool.slots.keys()):
        if sid != "slot_0":
            srv.state.slot_pool.slots.pop(sid, None)
    srv.state.slot_pool.configure(max_slots=3, idle_ttl_s=600)
    token = srv.state.token
    ws_url = f"/ws/extension?token={token}&profileId={srv.state.active_profile_id()}"

    connected = threading.Event()
    done = threading.Event()
    received_types: list[str] = []

    with TestClient(srv.app) as client:
        def _mock_ext() -> None:
            with client.websocket_connect(ws_url) as ws:
                ws.send_json(
                    {
                        "type": "HELLO",
                        "clientId": "ext_slot_ws_test",
                        "profileId": srv.state.active_profile_id(),
                        "version": f"{srv.MIN_EXTENSION_VERSION}-bridge",
                        "url": "https://gemini.google.com/app",
                    }
                )
                connected.set()
                while not done.is_set():
                    try:
                        msg = ws.receive_json()
                    except Exception:
                        break
                    mtype = msg.get("type")
                    received_types.append(str(mtype))
                    req_id = msg.get("requestId")
                    if mtype == "ENSURE_SLOT_WINDOW":
                        ws.send_json(
                            {
                                "type": "SLOT_WINDOW_READY",
                                "requestId": req_id,
                                "ok": True,
                                "slotId": msg.get("slotId"),
                                "windowId": 7001,
                                "tabId": 8001,
                                "created": True,
                                "url": "https://gemini.google.com/app",
                            }
                        )
                    elif mtype == "SEND_PROMPT":
                        tid = msg.get("turnId")
                        ws.send_json({"type": "TURN_DONE", "turnId": tid, "finalText": "slot-ok"})
                    elif mtype == "CLOSE_SLOT_WINDOW":
                        ws.send_json(
                            {
                                "type": "SLOT_WINDOW_CLOSED",
                                "requestId": req_id,
                                "ok": True,
                                "slotId": msg.get("slotId"),
                            }
                        )
                        break

        t = threading.Thread(target=_mock_ext, daemon=True)
        t.start()
        assert connected.wait(timeout=3.0)
        # Wait briefly for HELLO to register extension
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and srv.state.get_active_extension() is None:
            time.sleep(0.02)
        assert srv.state.get_active_extension() is not None

        resp = client.post(
            "/v1beta/models/gemini-web:streamGenerateContent?alt=sse",
            headers={"x-goog-api-key": token, "X-Bridge-Session": "tui-2"},
            json={"contents": [{"role": "user", "parts": [{"text": "hello slot 1"}]}]},
            timeout=10.0,
        )
        assert resp.status_code == 200
        assert "slot-ok" in resp.text

        close_resp = client.post(
            "/api/slots/slot_1/close",
            headers={"x-goog-api-key": token},
            timeout=10.0,
        )
        assert close_resp.status_code == 200
        assert close_resp.json().get("ok") is True

        done.set()
        t.join(timeout=3.0)

    assert "ENSURE_SLOT_WINDOW" in received_types
    assert "CLOSE_SLOT_WINDOW" in received_types


def test_reconcile_final_text_tail_avoids_duplicating_markdown_reflow() -> None:
    """Bold/formatting reflow near the start of finalText must NOT re-emit the whole body."""
    from bridge import server as srv

    streamed = (
        "1. 窗口遮挡与后台渲染节流**：即使每槽位独占独立窗口，在宿主机锁屏时仍可能触发遮挡检测。\n"
        "2. **Profile 并发锁冲突**：建议引入限流退避。\n"
        "[Subagent-A 完成]"
    )
    final_same = (
        "1. **窗口遮挡与后台渲染节流**：即使每槽位独占独立窗口，在宿主机锁屏时仍可能触发遮挡检测。\n"
        "2. **Profile 并发锁冲突**：建议引入限流退避。\n"
        "[Subagent-A 完成]"
    )
    assert srv._reconcile_final_text_tail(streamed, final_same) == ""

    # When genuine trailing text IS added after an earlier markdown reflow, emit ONLY the new tail.
    final_with_tail = final_same + "\n附注：已核验。"
    assert srv._reconcile_final_text_tail(streamed, final_with_tail) == "\n附注：已核验。"

    # Basic cases: empty streamed, exact prefix extension, identical text
    assert srv._reconcile_final_text_tail("", "hello") == "hello"
    assert srv._reconcile_final_text_tail("hello", "hello world") == " world"
    assert srv._reconcile_final_text_tail("hello", "hello") == ""

    # Early divergence where ending changed slightly must never duplicate the whole body
    long_streamed = "Alpha " + ("x" * 120) + " end-v1"
    long_final = "**Alpha** " + ("x" * 120) + " end-v2!"
    tail = srv._reconcile_final_text_tail(long_streamed, long_final)
    assert len(tail) < 30


def test_api_progress_routes_by_session_header(monkeypatch: pytest.MonkeyPatch) -> None:
    """GET /api/progress with X-Bridge-Session routes to the bound slot tab and never leaks slot_0."""
    from fastapi.testclient import TestClient
    from bridge import server as srv

    token = "test-progress-session-token"
    monkeypatch.setattr(srv.state, "token", token)
    monkeypatch.setattr(srv.state, "extensions", {})
    monkeypatch.setattr(
        srv.state,
        "slot_pool",
        SlotPool(
            primary_lock=srv.state.turn_lock,
            primary_session=srv.state.session,
            session_factory=srv.SessionMetrics,
            max_slots=3,
        ),
    )

    dummy_ext = srv.ExtensionConnection(
        client_id="ext_prog",
        ws=None,  # type: ignore[arg-type]
        profile_id=srv.state.active_profile_id(),
        editor_ready=True,
        url="https://gemini.google.com/app",
    )
    srv.state.extensions["ext_prog"] = dummy_ext

    # Bind agent-a to slot_1 with open tab_id=201
    res = srv.state.slot_pool.reserve("agent-a")
    assert res.slot is not None
    res.slot.tab_id = 201
    res.slot.window_id = 51

    sent_payloads: List[Dict[str, Any]] = []

    async def fake_send_ext_request(_ext, payload, timeout_s=30.0):
        sent_payloads.append(dict(payload))
        return {
            "type": "CONVERSATION_PROGRESS",
            "ok": True,
            "phase": "generating",
            "source": "slot_tab",
            "tabId": payload.get("tabId"),
            "tabActive": True,
            "progress": {
                "ok": True,
                "phase": "generating",
                "isGenerating": True,
                "conversationId": "conv_agent_a",
                "title": "Agent A Task",
                "url": "https://gemini.google.com/app/conv_agent_a",
                "answerChars": 42,
                "answerPreview": "Working on A...",
            },
        }

    monkeypatch.setattr(srv.state, "send_ext_request", fake_send_ext_request)

    with TestClient(srv.app) as client:
        # 1) Bound session routes directly to tabId=201 / slot_1
        r1 = client.get(
            "/api/progress",
            headers={"x-goog-api-key": token, "X-Bridge-Session": "agent-a"},
        )
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["ok"] is True
        assert d1["session_key"] == "agent-a"
        assert d1["slot_id"] == "slot_1"
        assert d1["tab_id"] == 201
        assert d1["phase"] == "generating"
        assert len(sent_payloads) == 1
        assert sent_payloads[0].get("tabId") == 201
        assert sent_payloads[0].get("slotId") == "slot_1"

        # 2) Unbound session returns idle without querying slot_0
        r2 = client.get(
            "/api/progress",
            headers={"x-goog-api-key": token, "X-Bridge-Session": "agent-never-started"},
        )
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2["ok"] is True
        assert d2["source"] == "unbound_session"
        assert d2["phase"] == "idle"
        assert len(sent_payloads) == 1  # did NOT call extension for slot_0!


def test_per_request_timeout_header_propagates_to_send_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    """X-Bridge-Timeout overrides default turn_timeout_s and forwards turnTimeoutS to extension SEND_PROMPT."""
    import threading
    import time
    from fastapi.testclient import TestClient
    from bridge import server as srv

    token = "test-timeout-token"
    monkeypatch.setattr(srv.state, "token", token)
    monkeypatch.setattr(srv.state, "extensions", {})
    monkeypatch.setattr(
        srv.state,
        "slot_pool",
        SlotPool(
            primary_lock=srv.state.turn_lock,
            primary_session=srv.state.session,
            session_factory=srv.SessionMetrics,
            max_slots=3,
        ),
    )

    seen_send_prompts: List[Dict[str, Any]] = []
    connected = threading.Event()
    done = threading.Event()

    with TestClient(srv.app) as client:
        def _mock_ext() -> None:
            with client.websocket_connect(f"/ws/extension?token={token}&profileId=default") as ws:
                ws.send_json(
                    {
                        "type": "HELLO",
                        "clientId": "ext_to_test",
                        "profileId": "default",
                        "version": srv.MIN_EXTENSION_VERSION,
                        "editorReady": True,
                        "url": "https://gemini.google.com/app",
                    }
                )
                connected.set()
                while not done.is_set():
                    msg = ws.receive_json()
                    mtype = msg.get("type")
                    if mtype == "ENSURE_SLOT_WINDOW":
                        ws.send_json(
                            {
                                "type": "SLOT_WINDOW_READY",
                                "requestId": msg.get("requestId"),
                                "ok": True,
                                "slotId": msg.get("slotId"),
                                "tabId": 301,
                                "windowId": 61,
                                "url": "https://gemini.google.com/app",
                            }
                        )
                    elif mtype == "SEND_PROMPT":
                        seen_send_prompts.append(msg)
                        ws.send_json(
                            {
                                "type": "TURN_DONE",
                                "turnId": msg.get("turnId"),
                                "finalText": "timeout-ok",
                            }
                        )
                        break

        t = threading.Thread(target=_mock_ext, daemon=True)
        t.start()
        assert connected.wait(timeout=3.0)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and srv.state.get_active_extension() is None:
            time.sleep(0.02)
        assert srv.state.get_active_extension() is not None

        resp = client.post(
            "/v1beta/models/gemini-web:streamGenerateContent?alt=sse",
            headers={
                "x-goog-api-key": token,
                "X-Bridge-Session": "quick-agent",
                "X-Bridge-Timeout": "45",
            },
            json={"contents": [{"role": "user", "parts": [{"text": "quick check"}]}]},
            timeout=10.0,
        )
        assert resp.status_code == 200
        assert "timeout-ok" in resp.text

        done.set()
        t.join(timeout=3.0)

    assert len(seen_send_prompts) == 1
    assert seen_send_prompts[0].get("turnTimeoutS") == 45


def test_cli_stream_plain_timeout_stops_session_and_exits_124(capsys: pytest.CaptureFixture[str]) -> None:
    """Headless stream_plain with timeout_s stops the session slot, emits structured timeout JSON, and exits 124."""
    import json
    import httpx
    from bridge import cli as cli_mod

    stop_calls: List[str] = []
    seen_headers: Dict[str, str] = {}

    class _HangingResp:
        status_code = 200

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def iter_lines(self):
            yield 'data: {"candidates":[{"content":{"parts":[{"text":"partial "}]}}]}'
            raise httpx.ReadTimeout("timed out")

    class _FakeClient:
        def stream(self, method, url, *, headers=None, json=None, timeout=None):
            seen_headers.update(headers or {})
            return _HangingResp()

        def post(self, url, *, timeout=None):
            stop_calls.append(url)
            return None

    rc = cli_mod.stream_plain(
        _FakeClient(),  # type: ignore[arg-type]
        "http://127.0.0.1:18765",
        "tok",
        "slow task",
        json_output=True,
        timeout_s=12.0,
    )
    assert rc == 124
    assert seen_headers.get("X-Bridge-Timeout") == "12"
    assert stop_calls == ["http://127.0.0.1:18765/api/turn/stop"]
    out = json.loads(capsys.readouterr().out.strip())
    assert out["ok"] is False
    assert out["timeout"] is True
    assert out["timeout_s"] == 12.0
    assert out["answer"] == "partial "

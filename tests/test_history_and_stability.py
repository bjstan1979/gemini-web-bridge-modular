"""Regression tests for /history exact fidelity, WS/SSE stability, and SDK stream hygiene."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient
from rich.console import Console

import bridge.server as srv
from bridge import cli as bridge_cli
from bridge.sdk import GeminiBridgeClient


def test_history_switch_preserves_full_multiline_prompt_and_long_reply_and_attachments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(srv, "USAGE_LEDGER_PATH", tmp_path / "usage.jsonl")
    monkeypatch.setattr(srv.state, "session", srv.SessionMetrics())
    srv.state.extensions.clear()
    srv.state.active_turn = None
    token = srv.state.token
    headers = {"x-goog-api-key": token}

    long_prompt = (
        "第一行：请完整核对以下配置项（长度超过160字符，不能被截断）\n"
        "第二行：" + ("ALPHA-" * 35) + "\n"
        "第三行：保留原始换行与结尾标记 END_PROMPT_MARKER"
    )
    long_reply = ("历史回复段落内容 " * 1600) + "\nFINAL_HISTORY_TAIL_MARKER"
    assert len(long_prompt) > 220
    assert len(long_reply) > 13000

    with TestClient(srv.app) as client:
        with client.websocket_connect(f"/ws/extension?token={token}&profileId=default") as ws:
            ws.send_json(
                {
                    "type": "HELLO",
                    "version": f"{srv.MIN_EXTENSION_VERSION}-bridge",
                    "clientId": "mock_hist_exact",
                    "profileId": "default",
                    "tabId": 77,
                    "url": "https://gemini.google.com/app",
                    "activeModel": "Pro",
                    "chatMode": "Task",
                    "conversationId": "",
                    "conversationTitle": "New Chat",
                    "isNewChat": True,
                    "editorReady": True,
                }
            )

            def responder() -> None:
                cmd = ws.receive_json()
                assert cmd["type"] == "OPEN_CONVERSATION"
                assert cmd["target"] == "2"
                ws.send_json(
                    {
                        "type": "CONVERSATION_OPENED",
                        "requestId": cmd["requestId"],
                        "ok": True,
                        "item": {
                            "id": "conv_exact_2",
                            "title": "长消息历史验证",
                            "url": "https://gemini.google.com/app/conv_exact_2",
                        },
                        "lastUserPrompt": long_prompt,
                        "lastReply": long_reply,
                        "lastReplyChars": len(long_reply),
                        "userTurnCount": 4,
                        "responseCount": 4,
                        "generatedFilesInLastTurn": 1,
                        "lastTurnGeneratedFiles": [
                            {"index": 1, "filename": "audit_report.pdf", "fileType": "pdf", "turnIndex": 4}
                        ],
                        "hasImagesInLastTurn": 2,
                        "phase": "completed",
                    }
                )

            t = threading.Thread(target=responder)
            t.start()

            r = client.post(
                "/v1beta/models/gemini-web:generateContent",
                headers=headers,
                json={"contents": [{"role": "user", "parts": [{"text": "/history 2"}]}]},
            )
            t.join(timeout=5)
            assert r.status_code == 200
            text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
            assert "END_PROMPT_MARKER" in text
            assert "第一行：请完整核对以下配置项" in text
            assert "第二行：ALPHA-" in text
            assert "FINAL_HISTORY_TAIL_MARKER" in text
            assert "内容过长已截断" not in text
            assert "audit_report.pdf" in text
            assert "2 张" in text
            assert srv.state.session.turn_count == 4


def test_execute_web_turn_survives_extension_ws_reconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    class DummyWS:
        def __init__(self) -> None:
            self.sent: List[Dict[str, Any]] = []

        async def send_text(self, raw: str) -> None:
            self.sent.append(json.loads(raw))

    async def _run() -> List[Dict[str, Any]]:
        old_ext = srv.ExtensionConnection(ws=DummyWS(), client_id="ext_old", profile_id="default", url="https://gemini.google.com/app")
        new_ext = srv.ExtensionConnection(ws=DummyWS(), client_id="ext_new", profile_id="default", url="https://gemini.google.com/app")
        srv.state.extensions.clear()
        srv.state.extensions[old_ext.client_id] = old_ext
        monkeypatch.setitem(srv.state.config, "stream", {"turn_timeout_s": 30, "ws_reconnect_grace_s": 10.0})

        async def _simulate_drop_and_reconnect() -> None:
            await asyncio.sleep(0.05)
            turn_id = next(iter(srv.state.active_turn_queues.keys()))
            # Disconnect old extension
            srv.state.extensions.pop(old_ext.client_id, None)
            await asyncio.sleep(0.15)
            # Reconnect under a new client_id
            srv.state.extensions[new_ext.client_id] = new_ext
            q = srv.state.active_turn_queues[turn_id]
            await q.put({"type": "STREAM_DELTA", "turnId": turn_id, "delta": "Recovered after reconnect."})
            await q.put({"type": "TURN_DONE", "turnId": turn_id, "finalText": "Recovered after reconnect."})

        task = asyncio.create_task(_simulate_drop_and_reconnect())
        events: List[Dict[str, Any]] = []
        async for ev in srv.execute_web_turn(old_ext, "hello", [], apply_prefix=False, count_in_session=False):
            events.append(ev)
        await task
        return events

    events = asyncio.run(_run())
    assert not any(ev["kind"] == "error" for ev in events)
    assert any(ev["kind"] == "done" and ev["final_text"] == "Recovered after reconnect." for ev in events)


def test_sse_keepalive_emits_during_silence() -> None:
    async def _slow_gen():
        await asyncio.sleep(0.08)
        yield {"ok": True}

    async def _run() -> List[Any]:
        out = []
        async for item in srv._iter_with_keepalive(_slow_gen(), interval_s=0.02):
            out.append(item)
        return out

    items = asyncio.run(_run())
    assert srv._SSE_KEEPALIVE in items
    assert {"ok": True} in items


def test_cli_stream_rich_flushes_trailing_sse_line_and_retries_transient_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    class FakeResp:
        def __init__(self, chunks: List[bytes]) -> None:
            self.status_code = 200
            self._chunks = chunks

        def iter_bytes(self, chunk_size: int = 128):
            yield from self._chunks

        def read(self) -> bytes:
            return b""

    class FlakyClient:
        def __init__(self) -> None:
            self.calls = 0

        @contextmanager
        def stream(self, method: str, url: str, **kwargs: Any):
            self.calls += 1
            if self.calls == 1:
                raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
            frame = json.dumps({"candidates": [{"content": {"parts": [{"text": "Recovered exact tail"}]}}]})
            # Intentionally omit trailing newline to verify final buffer flush
            yield FakeResp([f"data: {frame}".encode("utf-8")])

    client = FlakyClient()
    store: Dict[str, Any] = {}
    console = Console(record=True)
    rc = bridge_cli.stream_rich(
        console,
        client,  # type: ignore[arg-type]
        "http://127.0.0.1:18765",
        "tok",
        "hi",
        trace_mode="hidden",
        last_trace_store=store,
    )
    assert rc == 0
    assert client.calls == 2
    assert store.get("answer") == "Recovered exact tail"


def test_sdk_ask_stream_separates_thought_from_text() -> None:
    frame_thought = json.dumps({"candidates": [{"content": {"parts": [{"text": "thinking...", "thought": True}]}}]})
    frame_ans = json.dumps({"candidates": [{"content": {"parts": [{"text": "Final answer"}]}, "finishReason": "STOP"}]})

    class FakeResp:
        status_code = 200

        def iter_lines(self):
            yield ": keepalive"
            yield f"data: {frame_thought}"
            yield f"data: {frame_ans}"

        def read(self) -> bytes:
            return b""

    class FakeHttpClient:
        @contextmanager
        def stream(self, method: str, url: str, **kwargs: Any):
            yield FakeResp()

        def close(self) -> None:
            pass

    sdk = GeminiBridgeClient(base_url="http://127.0.0.1:18765", token="tok")
    sdk._client = FakeHttpClient()  # type: ignore[assignment]
    events = list(sdk.ask_stream("test"))
    assert len(events) == 2
    assert events[0]["thought"] == "thinking..."
    assert events[0]["text"] == ""
    assert events[1]["text"] == "Final answer"
    assert events[1]["thought"] == ""


def test_wait_for_extension_respects_profile_isolation() -> None:
    """wait_for_extension must never fall back to a different profile's extension."""
    other_ext = srv.ExtensionConnection(
        ws=object(),
        client_id="ext_personal",
        profile_id="personal",
        url="https://gemini.google.com/app",
    )
    srv.state.extensions.clear()
    srv.state.extensions[other_ext.client_id] = other_ext

    res = asyncio.run(srv.state.wait_for_extension(timeout_s=0.1, profile_id="work"))
    assert res is None

    res_same = asyncio.run(srv.state.wait_for_extension(timeout_s=0.1, profile_id="personal"))
    assert res_same is other_ext


def test_progress_matches_turn_rejects_stale_previous_turn() -> None:
    stale_prog = {
        "phase": "completed",
        "isGenerating": False,
        "lastUserPrompt": "Old question from turn 4",
        "answerPreview": "Old answer from turn 4",
    }
    assert srv._progress_matches_turn(
        stale_prog,
        turn_id="turn_5",
        prompt_text="New question for turn 5",
        out_text_acc="",
    ) is False

    matched_by_prompt = {
        "phase": "completed",
        "isGenerating": False,
        "lastUserPrompt": "New question for turn 5",
        "answerPreview": "Fresh answer for turn 5",
    }
    assert srv._progress_matches_turn(
        matched_by_prompt,
        turn_id="turn_5",
        prompt_text="New question for turn 5",
        out_text_acc="",
    ) is True

    matched_by_prefix = {
        "phase": "completed",
        "isGenerating": False,
        "lastUserPrompt": "",
        "answerPreview": "Partial streamed answer plus remaining tail",
    }
    assert srv._progress_matches_turn(
        matched_by_prefix,
        turn_id="turn_5",
        prompt_text="New question for turn 5",
        out_text_acc="Partial streamed answer",
    ) is True


def test_cli_stream_rich_does_not_repost_after_http_200_read_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    monkeypatch.setattr(
        bridge_cli,
        "_fetch_progress_report",
        lambda *_a, **_kw: (False, {}),
    )

    class MidStreamFailResp:
        status_code = 200

        def iter_bytes(self, chunk_size: int = 128):
            raise httpx.ReadError("connection reset after HTTP 200")
            yield b""  # pragma: no cover

        def read(self) -> bytes:
            return b""

    class OnceClient:
        def __init__(self) -> None:
            self.calls = 0

        @contextmanager
        def stream(self, method: str, url: str, **kwargs: Any):
            self.calls += 1
            yield MidStreamFailResp()

    client = OnceClient()
    console = Console(record=True)
    rc = bridge_cli.stream_rich(
        console,
        client,  # type: ignore[arg-type]
        "http://127.0.0.1:18765",
        "tok",
        "hi",
        trace_mode="hidden",
    )
    assert rc == 1
    assert client.calls == 1, "must not re-POST prompt after server already accepted with HTTP 200"


def test_history_switch_omits_duplicate_summary_when_client_renders(tmp_path: Path, monkeypatch) -> None:
    """/history 2 must not print a "last reply" block when the TUI will replay the turn itself."""
    from bridge import server as srv
    from fastapi.testclient import TestClient

    from bridge.core.models import ExtensionConnection

    ext = ExtensionConnection(
        client_id="ext_1",
        ws=SimpleNamespace(close=AsyncMock(), send_text=AsyncMock()),
        profile_id="default",
        editor_ready=True,
        url="https://gemini.google.com/app/abc",
        active_model="Neon",
        chat_mode="Task",
        conversation_id="abc",
        conversation_title="Conversation History Retrieval",
        tab_id=7,
    )

    calls: list[dict] = []

    async def fake_send(_ext, payload, **_kw):
        calls.append(payload)
        if payload.get("type") == "OPEN_CONVERSATION":
            return {
                "ok": True,
                "item": {"id": "abc", "title": "Conversation History Retrieval", "url": "https://gemini.google.com/app/abc"},
                "userTurnCount": 1,
                "lastUserPrompt": "/hisotry 2",
                "lastReply": "Assuming you meant /history 2.",
                "phase": "completed",
            }
        return {"ok": True}

    monkeypatch.setattr(srv.state, "get_active_extension", lambda: ext)
    monkeypatch.setattr(srv.state, "send_ext_request", fake_send)
    monkeypatch.setattr(srv.state, "broadcast_companion", AsyncMock())

    body = {"contents": [{"role": "user", "parts": [{"text": "/history 2"}]}]}
    with TestClient(srv.app) as client:
        terse = client.post(
            "/v1beta/models/gemini-web:generateContent",
            json=body,
            headers={"x-goog-api-key": srv.state.token, "X-Bridge-Full-Prompt": "0"},
        )
        verbose = client.post(
            "/v1beta/models/gemini-web:generateContent",
            json=body,
            headers={"x-goog-api-key": srv.state.token},
        )

    def _text(resp) -> str:
        cands = resp.json().get("candidates") or []
        return "".join(p.get("text", "") for p in (cands[0]["content"]["parts"] if cands else []))

    assert "已切换到历史会话" in _text(terse)
    assert "最后一条回复" not in _text(terse)
    assert "上一条提问" not in _text(terse)
    assert "最后一条回复" in _text(verbose)


def test_stream_rich_forwards_client_render_flag_and_session_header() -> None:
    """The stream request must inherit client headers, or the duplicate-summary flag is lost."""
    seen: Dict[str, Any] = {}

    class Resp:
        status_code = 200

        def iter_bytes(self, chunk_size: int = 128):
            frame = json.dumps({"candidates": [{"content": {"parts": [{"text": "ok"}]}}]})
            yield f"data: {frame}\n".encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class Client:
        def __init__(self) -> None:
            self.headers = {"X-Bridge-Session": "tui-2", "X-Bridge-Full-Prompt": "0"}

        def stream(self, method: str, url: str, **kwargs: Any):
            seen.update(kwargs.get("headers") or {})
            return Resp()

        def post(self, *a, **k):
            return object()

    bridge_cli.stream_rich(
        Console(record=True),
        Client(),  # type: ignore[arg-type]
        "http://127.0.0.1:18765",
        "tok",
        "hi",
        trace_mode="hidden",
    )
    assert seen.get("X-Bridge-Full-Prompt") == "0"
    assert seen.get("X-Bridge-Session") == "tui-2"
    assert seen.get("x-goog-api-key") == "tok"


def test_tui_task_job_asks_for_no_last_reply_summary(monkeypatch) -> None:
    """The task manager streams its own replay, so the server must send one status line."""
    from bridge.tui_tasks import TuiTaskManager

    seen: Dict[str, Any] = {}

    class Resp:
        status_code = 200

        def iter_bytes(self, chunk_size: int = 128):
            frame = json.dumps({"candidates": [{"content": {"parts": [{"text": "done"}]}}]})
            yield f"data: {frame}\n".encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class Client:
        def __init__(self, headers):
            self.headers = dict(headers)

        def stream(self, method: str, url: str, **kwargs: Any):
            seen.update(kwargs.get("headers") or {})
            return Resp()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    manager = TuiTaskManager(
        base_url="http://127.0.0.1:18765",
        token="tok",
        client_factory=lambda headers: Client(headers),
    )
    session = manager.active_session
    job = manager.start_turn(session, "/history 1")
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and job.status == "running":
        time.sleep(0.02)
    assert seen.get("X-Bridge-Full-Prompt") == "0"
    assert seen.get("x-goog-api-key") == "tok"

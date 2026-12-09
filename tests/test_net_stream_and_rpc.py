"""Pytest suite for StreamGenerate raw stream parsing, batchexecute RPC history, and read-only /history during active tasks."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List

import pytest

import bridge.server as srv


def test_net_stream_and_rpc_js() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is not on PATH")
    script = Path(__file__).with_suffix(".cjs")
    subprocess.run([node, str(script)], check=True, timeout=15)


def test_history_is_readonly_when_task_turn_lock_is_active(monkeypatch: pytest.MonkeyPatch) -> None:
    """When a Task turn holds state.turn_lock, /history <N> must pass readOnly=True and preserve active session state."""

    class DummyWS:
        async def send_text(self, raw: str) -> None:
            pass

    captured_payloads: List[Dict[str, Any]] = []

    async def fake_send_ext_request(
        ext: srv.ExtensionConnection,
        payload: Dict[str, Any],
        timeout_s: float = 35.0,
    ) -> Dict[str, Any]:
        captured_payloads.append(dict(payload))
        return {
            "ok": True,
            "source": "rpc",
            "readOnly": bool(payload.get("readOnly")),
            "item": {
                "id": "conv_other_2",
                "title": "历史会话 2",
                "url": "https://gemini.google.com/app/conv_other_2",
            },
            "lastUserPrompt": "历史问题原文",
            "lastReply": "历史回复完整 Markdown",
            "lastReplyChars": len("历史回复完整 Markdown"),
            "userTurnCount": 7,
            "responseCount": 7,
        }

    async def _run() -> str:
        ext = srv.ExtensionConnection(
            ws=DummyWS(),
            client_id="ext_active_task",
            profile_id="default",
            url="https://gemini.google.com/app/conv_running_task",
            conversation_id="conv_running_task",
            conversation_title="正在执行的 Task",
            is_new_chat=False,
        )
        monkeypatch.setattr(srv.state, "extensions", {"default": ext})
        monkeypatch.setattr(srv.state, "session", srv.SessionMetrics(turn_count=3))
        monkeypatch.setattr(srv.state, "send_ext_request", fake_send_ext_request)

        async with srv.state.turn_lock:
            chunks: List[str] = []
            async for chunk in srv.stream_turn_chunks(
                body={"contents": [{"role": "user", "parts": [{"text": "/history 2"}]}]},
                model_alias="gemini-web",
            ):
                if isinstance(chunk, dict):
                    parts = (
                        ((chunk.get("candidates") or [{}])[0].get("content") or {}).get("parts")
                        or []
                    )
                    for part in parts:
                        if isinstance(part, dict) and part.get("text"):
                            chunks.append(str(part["text"]))

        assert len(captured_payloads) == 1
        assert captured_payloads[0]["type"] == "OPEN_CONVERSATION"
        assert captured_payloads[0]["target"] == "2"
        assert captured_payloads[0].get("readOnly") is True

        # Active Task session metadata must remain untouched
        assert srv.state.session.turn_count == 3
        assert ext.conversation_id == "conv_running_task"
        assert ext.conversation_title == "正在执行的 Task"
        return "".join(chunks)

    rendered = asyncio.run(_run())
    assert "只读，未打断当前运行中的 Task" in rendered
    assert "历史会话 2" in rendered
    assert "历史问题原文" in rendered
    assert "历史回复完整 Markdown" in rendered
    assert "当前仍有 Task 运行中" in rendered
    assert "接下来直接输入消息即可在该历史会话中继续对话" not in rendered

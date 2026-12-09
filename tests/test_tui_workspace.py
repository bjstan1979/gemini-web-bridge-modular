"""Tests for automatic interactive TUI workspace persistence & restoration."""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from typing import Any, Dict, List

import httpx
from rich.console import Console

from bridge import cli as bridge_cli
from bridge.tui_tasks import TuiTaskManager
from bridge.tui_workspace import (
    load_workspace_state,
    save_workspace_state,
    workspace_state_path,
)


def test_workspace_save_and_load_round_trip(tmp_path: Path) -> None:
    existing_file = tmp_path / "keep.txt"
    existing_file.write_text("hi", encoding="utf-8")
    missing_file = tmp_path / "gone.txt"

    mgr = TuiTaskManager(base_url="http://127.0.0.1:18765", token="tok")
    s1 = mgr.active_session
    s1.conversation_id = "conv_main_1"
    s1.conversation_url = "https://gemini.google.com/app/conv_main_1"
    s1.turn_count = 1
    mgr.record_turn(
        s1,
        prompt="总结 README",
        answer="这是 README 总结。",
        thought_steps=["读取 README", "提炼要点"],
        elapsed_s=4,
    )

    s2 = mgr.create_session(title="性能排查", switch=True)
    s2.conversation_id = "conv_sec_2"
    s2.conversation_url = "https://gemini.google.com/app/conv_sec_2"
    s2.turn_count = 2
    mgr.record_turn(
        s2,
        prompt="分析慢查询",
        answer="建议添加组合索引。",
        thought_steps=[],
        elapsed_s=7,
    )

    ws_path = workspace_state_path(tmp_path)
    ok = save_workspace_state(
        ws_path,
        task_snapshot=mgr.to_snapshot(),
        trace_mode="expanded",
        queued_attachments=[str(existing_file), str(missing_file)],
        turn_history=[{"turn_no": 1, "prompt": "总结 README", "steps": ["读取 README"], "elapsed_s": 4}],
    )
    assert ok is True
    assert ws_path.exists()

    loaded = load_workspace_state(ws_path)
    assert loaded is not None
    assert loaded["trace_mode"] == "expanded"
    assert loaded["queued_attachments"] == [str(existing_file)]
    assert len(loaded["turn_history"]) == 1

    mgr2 = TuiTaskManager(base_url="http://127.0.0.1:18765", token="tok")
    assert mgr2.restore_from_snapshot(loaded["tasks"]) is True
    assert mgr2.active_index == 2
    assert mgr2.active_session.session_key == "tui-2"
    assert mgr2.active_session.conversation_id == "conv_sec_2"
    assert mgr2.active_session.conversation_url == "https://gemini.google.com/app/conv_sec_2"
    assert mgr2.active_session.transcript[-1]["answer"] == "建议添加组合索引。"
    assert mgr2.get_session(1) is not None
    assert mgr2.get_session(1).conversation_id == "conv_main_1"  # type: ignore[union-attr]
    # Creating a third session keeps incrementing cleanly without colliding with #2
    s3 = mgr2.create_session(switch=False)
    assert s3.index == 3

    # Corrupt file returns None safely
    bad_path = tmp_path / "corrupt.json"
    bad_path.write_text("{not valid json", encoding="utf-8")
    assert load_workspace_state(bad_path) is None


def test_run_tui_auto_saves_and_restores_exact_window_on_reentry(tmp_path: Path, monkeypatch) -> None:
    ws_path = tmp_path / "tui_workspace_state.json"
    restore_calls: List[Dict[str, Any]] = []

    # Pre-seed a saved workspace representing what the user had when exiting CLI
    mgr_seed = TuiTaskManager(base_url="http://127.0.0.1:18765", token="tok")
    s1 = mgr_seed.active_session
    s1.title = "主任务一"
    s1.turn_count = 1
    s1.conversation_id = "conv_111111"
    s1.conversation_url = "https://gemini.google.com/app/conv_111111"
    mgr_seed.record_turn(s1, prompt="帮我审计 auth.py", answer="已发现 2 个边界问题。", thought_steps=["检查 auth.py"], elapsed_s=5)

    s2 = mgr_seed.create_session(title="并发任务二", switch=True)
    s2.turn_count = 1
    s2.conversation_id = "conv_222222"
    s2.conversation_url = "https://gemini.google.com/app/conv_222222"
    mgr_seed.record_turn(s2, prompt="帮我写一个单测", answer="这是完整单测代码。", thought_steps=["构造 mock"], elapsed_s=3)

    save_workspace_state(
        ws_path,
        task_snapshot=mgr_seed.to_snapshot(),
        trace_mode="hidden",
        queued_attachments=[],
        turn_history=[{"turn_no": 1, "prompt": "帮我审计 auth.py", "steps": ["检查 auth.py"], "elapsed_s": 5}],
    )

    output_buf = io.StringIO()

    def _console_factory(*a: Any, **kw: Any) -> Console:
        return Console(file=output_buf, force_terminal=False, width=100)

    monkeypatch.setattr(bridge_cli, "Console", _console_factory)
    monkeypatch.setattr(bridge_cli, "reap_stale_tty_clis", lambda: [])
    monkeypatch.setattr(bridge_cli, "install_windows_close_hook", lambda: None)
    monkeypatch.setattr(bridge_cli, "shutdown_all_processes", lambda: None)
    monkeypatch.setattr(bridge_cli, "start_background_update_check", lambda *a, **kw: None)
    monkeypatch.setattr(bridge_cli, "print_banner", lambda *a, **kw: None)

    scripted_inputs = iter(["/task 1", "/exit"])

    class FakePromptSession:
        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        def prompt(self, *a: Any, **kw: Any) -> str:
            return next(scripted_inputs)

    monkeypatch.setattr(bridge_cli, "PromptSession", FakePromptSession)

    def _mock_transport(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/state":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "config": {"pool": {"max_slots": 3}},
                    "extension": {"conversation_id": "conv_111111", "url": "https://gemini.google.com/app/conv_111111"},
                },
            )
        if request.url.path == "/api/slots/restore":
            restore_calls.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"ok": True, "restored": True})
        if request.url.path == "/api/slots":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "slots": [
                        {"slot_id": "slot_1", "session_key": "tui-2", "conversation_id": "conv_222222", "url": "https://gemini.google.com/app/conv_222222"}
                    ],
                },
            )
        return httpx.Response(200, json={"ok": True})

    with httpx.Client(transport=httpx.MockTransport(_mock_transport)) as cli:
        rc = bridge_cli.run_tui(
            cli,
            "http://127.0.0.1:18765",
            "tok",
            workspace_path=ws_path,
        )

    assert rc == 0
    rendered = output_buf.getvalue()
    # On startup, active session #2's saved transcript was visually replayed
    assert "已恢复上次退出时的会话窗口" in rendered
    assert "帮我写一个单测" in rendered
    assert "这是完整单测代码" in rendered
    # Switching to /task 1 replayed session #1's saved transcript
    assert "帮我审计 auth.py" in rendered
    assert "已发现 2 个边界问题" in rendered
    # Both sessions were restored on bridge
    assert {c["session_key"] for c in restore_calls} == {"", "tui-2"}
    # Because we switched to #1 before /exit, saved active_index is now updated to 1!
    reloaded = load_workspace_state(ws_path)
    assert reloaded is not None
    assert reloaded["tasks"]["active_index"] == 1
    assert reloaded["trace_mode"] == "hidden"


def test_run_tui_fresh_flag_skips_restoring_previous_window(tmp_path: Path, monkeypatch) -> None:
    ws_path = tmp_path / "tui_workspace_state.json"
    mgr_seed = TuiTaskManager(base_url="http://127.0.0.1:18765", token="tok")
    mgr_seed.record_turn(mgr_seed.active_session, prompt="old prompt", answer="old answer")
    save_workspace_state(ws_path, task_snapshot=mgr_seed.to_snapshot())

    output_buf = io.StringIO()
    monkeypatch.setattr(bridge_cli, "Console", lambda *a, **kw: Console(file=output_buf, force_terminal=False, width=100))
    monkeypatch.setattr(bridge_cli, "reap_stale_tty_clis", lambda: [])
    monkeypatch.setattr(bridge_cli, "install_windows_close_hook", lambda: None)
    monkeypatch.setattr(bridge_cli, "shutdown_all_processes", lambda: None)
    monkeypatch.setattr(bridge_cli, "start_background_update_check", lambda *a, **kw: None)
    monkeypatch.setattr(bridge_cli, "print_banner", lambda *a, **kw: None)

    class FakePromptSession:
        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        def prompt(self, *a: Any, **kw: Any) -> str:
            return "/exit"

    monkeypatch.setattr(bridge_cli, "PromptSession", FakePromptSession)

    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"ok": True, "config": {}}))) as cli:
        rc = bridge_cli.run_tui(cli, "http://127.0.0.1:18765", "tok", fresh=True, workspace_path=ws_path)

    assert rc == 0
    assert "old prompt" not in output_buf.getvalue()
    assert "已恢复上次退出时的会话窗口" not in output_buf.getvalue()


def test_server_restore_secondary_slot_forwards_target_url_on_lazy_open() -> None:
    from fastapi.testclient import TestClient
    from bridge import server as srv
    from bridge.slot_pool import SlotPool

    srv.state.extensions.clear()
    srv.state.pending_requests.clear()
    srv.state.slot_pool = SlotPool(
        primary_lock=srv.state.turn_lock,
        primary_session=srv.state.session,
        session_factory=type(srv.state.session),
        max_slots=3,
    )
    token = srv.state.token
    saved_url = "https://gemini.google.com/app/restored_abc123"

    with TestClient(srv.app) as client:
        r = client.post(
            "/api/slots/restore",
            headers={"x-goog-api-key": token},
            json={
                "session_key": "tui-2",
                "conversation_id": "restored_abc123",
                "conversation_url": saved_url,
                "conversation_title": "Restored Task",
                "turn_count": 3,
            },
        )
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["restored"] is True
        assert body["slot_id"] == "slot_1"
        assert body["lazy"] is True

    slot = srv.state.slot_pool.find_by_session_key("tui-2")
    assert slot is not None
    assert slot.tab_id is None  # Lazy: did not open Chrome window eagerly!
    assert slot.url == saved_url

    # When the first turn actually opens the slot window, _ensure_slot_window must forward targetUrl!
    captured_payloads: List[Dict[str, Any]] = []

    async def _fake_send(ext: Any, payload: Dict[str, Any], timeout_s: float = 30.0) -> Dict[str, Any]:
        captured_payloads.append(dict(payload))
        return {"ok": True, "slotId": slot.slot_id, "windowId": 300, "tabId": 400, "created": True, "url": saved_url}

    orig_send = srv.state.send_ext_request
    srv.state.send_ext_request = _fake_send  # type: ignore[method-assign]
    try:
        res = srv.state.slot_pool.reserve("tui-2")
        assert res.slot is slot
        assert res.needs_window is True
        assert res.needs_new_chat is False
        ok, err = asyncio.run(srv._ensure_slot_window(object(), slot, new_chat=res.needs_new_chat))  # type: ignore[arg-type]
        assert ok is True, err
        assert captured_payloads[0]["type"] == "ENSURE_SLOT_WINDOW"
        assert captured_payloads[0]["targetUrl"] == saved_url
    finally:
        srv.state.send_ext_request = orig_send  # type: ignore[method-assign]

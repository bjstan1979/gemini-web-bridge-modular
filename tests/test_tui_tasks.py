"""Unit tests for interactive TUI multi-task background manager."""

from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager
from typing import Any, Dict, List

from bridge.tui_tasks import TuiTaskManager


def test_tui_task_manager_runs_background_job_and_supports_detach_and_switch() -> None:
    release_job1 = threading.Event()
    captured_headers: List[Dict[str, str]] = []

    class FakeResp:
        def __init__(self, chunks: List[bytes], gate: threading.Event | None = None) -> None:
            self.status_code = 200
            self._chunks = chunks
            self._gate = gate

        def iter_bytes(self, chunk_size: int = 128):
            yield self._chunks[0]
            if self._gate is not None:
                self._gate.wait(timeout=3.0)
            for ch in self._chunks[1:]:
                yield ch

        def read(self) -> bytes:
            return b""

    class FakeClient:
        def __init__(self, headers: Dict[str, str]) -> None:
            self._headers = dict(headers)

        def __enter__(self) -> "FakeClient":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        @contextmanager
        def stream(self, method: str, url: str, headers: Dict[str, str], json: Dict[str, Any], **kw: Any):
            captured_headers.append(dict(headers))
            prompt = json["contents"][0]["parts"][0]["text"]
            if "long-task" in prompt:
                f1 = f"data: {__import__('json').dumps({'candidates': [{'content': {'parts': [{'text': 'step1', 'thought': True}]}}]})}\n".encode()
                f2 = f"data: {__import__('json').dumps({'candidates': [{'content': {'parts': [{'text': 'final answer 1'}]}}]})}\n".encode()
                yield FakeResp([f1, f2], gate=release_job1)
            else:
                f_fast = f"data: {__import__('json').dumps({'candidates': [{'content': {'parts': [{'text': 'fast answer 2'}]}}]})}\n".encode()
                yield FakeResp([f_fast], gate=None)

    mgr = TuiTaskManager(
        base_url="http://127.0.0.1:18765",
        token="tok",
        client_factory=FakeClient,
    )

    # 1) Start long task in session #1 (primary slot_0 -> no X-Bridge-Session header)
    s1 = mgr.active_session
    j1 = mgr.start_turn(s1, "run long-task", attached=True)

    # Read initial thought chunk, then simulate Ctrl+B detach
    events, cursor, status, _ = j1.read_events_since(0, wait_s=1.0)
    assert events == [("thought", "step1")]
    assert status == "running"
    j1.attached = False  # Detached!

    # 2) Open new concurrent session #2 while #1 is still running in background
    s2 = mgr.create_session(switch=True)
    assert s2.index == 2
    assert s2.session_key == "tui-2"
    assert mgr.active_index == 2
    assert "#1 运行中" in mgr.background_badge()

    j2 = mgr.start_turn(s2, "quick question", attached=True)
    assert j2.thread is not None
    j2.thread.join(timeout=3.0)
    assert j2.status == "done"
    assert j2.answer_text == "fast answer 2"
    assert captured_headers[1].get("X-Bridge-Session") == "tui-2"
    assert "X-Bridge-Session" not in captured_headers[0]

    # 3) Release task #1 to finish in background while user is still on #2
    release_job1.set()
    assert j1.thread is not None
    j1.thread.join(timeout=3.0)
    assert j1.status == "done"
    assert j1.unseen_done is True
    assert "#1 ✓已完成" in mgr.background_badge()

    # 4) Switch back to #1 and read the completed answer
    switched = mgr.switch_session(1)
    assert switched is s1
    assert s1.current_job is j1
    assert j1.answer_text == "final answer 1"


def test_tui_task_manager_cannot_remove_primary_or_running_session() -> None:
    mgr = TuiTaskManager(base_url="http://127.0.0.1:18765", token="tok")
    ok_pri, _ = mgr.remove_session(1)
    assert ok_pri is False

    s2 = mgr.create_session(switch=True)
    ok_rm, _ = mgr.remove_session(s2.index)
    assert ok_rm is True
    assert mgr.active_index == 1


def test_attach_job_live_ctrl_b_detach_and_reattach() -> None:
    import io
    from rich.console import Console
    from bridge import cli as bridge_cli

    gate = threading.Event()

    class FakeResp:
        status_code = 200

        def iter_bytes(self, chunk_size: int = 128):
            f1 = f"data: {json.dumps({'candidates': [{'content': {'parts': [{'text': 'analyzing repo', 'thought': True}]}}]})}\n".encode()
            f2 = f"data: {json.dumps({'candidates': [{'content': {'parts': [{'text': 'part-1 '}]}}]})}\n".encode()
            f3 = f"data: {json.dumps({'candidates': [{'content': {'parts': [{'text': 'part-2'}]}}]})}\n".encode()
            yield f1
            yield f2
            gate.wait(timeout=3.0)
            yield f3

        def read(self) -> bytes:
            return b""

    class FakeClient:
        def __init__(self, headers: Dict[str, str]) -> None:
            self._headers = dict(headers)

        def __enter__(self) -> "FakeClient":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        @contextmanager
        def stream(self, method: str, url: str, headers: Dict[str, str], json: Dict[str, Any], **kw: Any):
            yield FakeResp()

    mgr = TuiTaskManager(
        base_url="http://127.0.0.1:18765",
        token="tok",
        client_factory=FakeClient,
    )
    sess = mgr.active_session
    job = mgr.start_turn(sess, "deep audit", attached=True)

    # Wait until first answer chunk arrives, then simulate pressing Ctrl+B
    polls = {"n": 0}

    def _poll_ctrl_b() -> bool:
        polls["n"] += 1
        return bool(job.answer_text) and polls["n"] >= 1

    buf = io.StringIO()
    console = Console(file=buf, force_terminal=False, width=100)
    trace_store: Dict[str, Any] = {}
    outcome, ans = bridge_cli.attach_job_live(
        console,
        mgr,
        sess,
        job,
        last_trace_store=trace_store,
        poll_detach_key=_poll_ctrl_b,
    )
    assert outcome == "detached"
    assert ans == ""
    assert job.status == "running"
    assert job.attached is False
    assert "已切入后台" in buf.getvalue()

    # Now release gate and re-attach live -> should replay & finish cleanly
    threading.Timer(0.05, gate.set).start()
    buf2 = io.StringIO()
    console2 = Console(file=buf2, force_terminal=False, width=100)
    outcome2, ans2 = bridge_cli.attach_job_live(
        console2,
        mgr,
        sess,
        job,
        last_trace_store=trace_store,
        poll_detach_key=lambda: False,
    )
    assert outcome2 == "done"
    assert ans2 == "part-1 part-2"
    assert job.unseen_done is False
    assert trace_store["answer"] == "part-1 part-2"
    assert trace_store["steps"] == ["analyzing repo"]


def test_handle_multitask_commands_new_bg_switch_and_close() -> None:
    import io
    import httpx
    from rich.console import Console
    from bridge import cli as bridge_cli

    gate = threading.Event()
    closed_slots: List[str] = []

    class FakeSseResp:
        status_code = 200

        def iter_bytes(self, chunk_size: int = 128):
            f1 = f"data: {json.dumps({'candidates': [{'content': {'parts': [{'text': 'working'}]}}]})}\n".encode()
            yield f1
            gate.wait(timeout=3.0)

        def read(self) -> bytes:
            return b""

    class FakeSseClient:
        def __init__(self, headers: Dict[str, str]) -> None:
            self._headers = dict(headers)

        def __enter__(self) -> "FakeSseClient":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        @contextmanager
        def stream(self, method: str, url: str, headers: Dict[str, str], json: Dict[str, Any], **kw: Any):
            yield FakeSseResp()

    def _mock_transport(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/slots" and request.method == "GET":
            return httpx.Response(
                200,
                json={"slots": [{"slot_id": "slot_1", "session_key": "tui-2", "busy": False}]},
            )
        if request.url.path == "/api/slots/slot_1/close" and request.method == "POST":
            closed_slots.append("slot_1")
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(200, json={"ok": True})

    mgr = TuiTaskManager(
        base_url="http://127.0.0.1:18765",
        token="tok",
        client_factory=FakeSseClient,
    )
    rest_client = httpx.Client(transport=httpx.MockTransport(_mock_transport))
    buf = io.StringIO()
    console = Console(file=buf, force_terminal=False, width=100)
    sent_turns: List[str] = []
    presented: List[int] = []

    # Start running job on #1 (detached)
    j1 = mgr.start_turn(mgr.active_session, "long task 1", attached=False)

    # Smart /new while #1 is running -> opens concurrent session #2 and sends prompt
    handled = bridge_cli._handle_multitask_command(
        "/new quick task 2",
        console=console,
        client=rest_client,
        base_url="http://127.0.0.1:18765",
        task_manager=mgr,
        send_turn=lambda p: (sent_turns.append(p) or (0, "ok")),
        present_session=lambda s: presented.append(s.index),
        prepare_prompt=lambda p: p,
        queued_attachments=[],
    )
    assert handled is True
    assert mgr.active_index == 2
    assert rest_client.headers.get("X-Bridge-Session") == "tui-2"
    assert sent_turns == ["quick task 2"]

    # /bg starts #3 in background without switching away from #2
    handled_bg = bridge_cli._handle_multitask_command(
        "/bg background task 3",
        console=console,
        client=rest_client,
        base_url="http://127.0.0.1:18765",
        task_manager=mgr,
        send_turn=lambda p: (0, "ok"),
        present_session=lambda s: presented.append(s.index),
        prepare_prompt=lambda p: p,
        queued_attachments=[],
    )
    assert handled_bg is True
    assert mgr.active_index == 2
    assert 3 in mgr.sessions
    assert mgr.sessions[3].is_running is True

    # /tasks renders table
    assert bridge_cli._handle_multitask_command(
        "/tasks",
        console=console,
        client=rest_client,
        base_url="http://127.0.0.1:18765",
        task_manager=mgr,
        send_turn=lambda p: (0, "ok"),
        present_session=lambda s: presented.append(s.index),
        prepare_prompt=lambda p: p,
        queued_attachments=[],
    ) is True

    # /task 1 switches back to #1
    assert bridge_cli._handle_multitask_command(
        "/task 1",
        console=console,
        client=rest_client,
        base_url="http://127.0.0.1:18765",
        task_manager=mgr,
        send_turn=lambda p: (0, "ok"),
        present_session=lambda s: presented.append(s.index),
        prepare_prompt=lambda p: p,
        queued_attachments=[],
    ) is True
    assert mgr.active_index == 1
    assert presented == [1]

    # /task close 2 closes idle session #2 and hits backend /api/slots/slot_1/close
    assert bridge_cli._handle_multitask_command(
        "/task close 2",
        console=console,
        client=rest_client,
        base_url="http://127.0.0.1:18765",
        task_manager=mgr,
        send_turn=lambda p: (0, "ok"),
        present_session=lambda s: presented.append(s.index),
        prepare_prompt=lambda p: p,
        queued_attachments=[],
    ) is True
    assert 2 not in mgr.sessions
    assert closed_slots == ["slot_1"]

    gate.set()
    if j1.thread:
        j1.thread.join(timeout=3.0)
    if mgr.sessions[3].current_job and mgr.sessions[3].current_job.thread:
        mgr.sessions[3].current_job.thread.join(timeout=3.0)
    rest_client.close()


def test_secondary_session_cli_exit_does_not_shutdown_shared_bridge(tmp_path, monkeypatch) -> None:
    import httpx
    from bridge import cli as bridge_cli

    shutdown_called = {"n": 0}
    hook_called = {"n": 0}

    monkeypatch.setattr(bridge_cli, "reap_stale_tty_clis", lambda: [])
    monkeypatch.setattr(bridge_cli, "install_windows_close_hook", lambda: hook_called.__setitem__("n", hook_called["n"] + 1))
    monkeypatch.setattr(bridge_cli, "shutdown_all_processes", lambda: shutdown_called.__setitem__("n", shutdown_called["n"] + 1))
    monkeypatch.setattr(bridge_cli, "start_background_update_check", lambda *a, **kw: None)
    monkeypatch.setattr(bridge_cli, "fetch_state", lambda *a, **kw: {"ok": True, "config": {}})
    monkeypatch.setattr(bridge_cli, "print_banner", lambda *a, **kw: None)

    class FakePromptSession:
        def __init__(self, *a, **kw) -> None:
            pass

        def prompt(self, *a, **kw) -> str:
            return "/exit"

    monkeypatch.setattr(bridge_cli, "PromptSession", FakePromptSession)

    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"ok": True}))) as cli:
        rc = bridge_cli.run_tui(
            cli,
            "http://127.0.0.1:18765",
            "tok",
            session_key="agent-b",
            workspace_path=tmp_path / "ws_agent_b.json",
        )

    assert rc == 0
    assert hook_called["n"] == 0
    assert shutdown_called["n"] == 0

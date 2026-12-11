"""Tests for Issue 1 (/tasks default task mismatch & deletion) and Issue 2 (1:1 Web state sync)."""

from __future__ import annotations

import io
import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, List

import httpx
from fastapi.testclient import TestClient
from rich.console import Console

from bridge import cli as bridge_cli
from bridge import server as srv
from bridge.slot_pool import SlotPool
from bridge.tui_tasks import TuiTaskManager
from bridge.tui_workspace import load_workspace_state, save_workspace_state


def test_issue1_can_delete_default_session_and_not_resurrect_on_restore(tmp_path: Path) -> None:
    """Primary/default session #1 can be deleted when other sessions exist and stays deleted across restarts."""
    mgr = TuiTaskManager(base_url="http://127.0.0.1:18765", token="tok")
    s1 = mgr.active_session
    s1.title = "旧的默认历史任务"
    s1.turn_count = 3
    s1.conversation_id = "old_conv_1"

    s2 = mgr.create_session(title="真实任务二", switch=False)
    assert s2 is not None
    s2.conversation_id = "real_conv_2"
    s2.turn_count = 2

    # Deleting #1 (default) must succeed and switch active_index to #2
    ok, err = mgr.remove_session(1)
    assert ok is True
    assert err == ""
    assert 1 not in mgr.sessions
    assert mgr.active_index == s2.index
    assert mgr.active_session.session_key == "tui-2"

    # Saving & restoring snapshot must NOT resurrect #1 (default)
    ws_path = tmp_path / "ws.json"
    assert save_workspace_state(ws_path, task_snapshot=mgr.to_snapshot()) is True
    loaded = load_workspace_state(ws_path)
    assert loaded is not None

    mgr2 = TuiTaskManager(base_url="http://127.0.0.1:18765", token="tok")
    assert mgr2.restore_from_snapshot(loaded["tasks"]) is True
    assert [s.index for s in mgr2.list_sessions()] == [2]
    assert mgr2.active_index == 2
    assert mgr2.active_session.session_key == "tui-2"


def test_issue1_delete_sole_stale_default_session_resets_cleanly() -> None:
    """When #1 (default) is the only session and holds stale history, /task close 1 resets it instead of refusing."""
    mgr = TuiTaskManager(base_url="http://127.0.0.1:18765", token="tok")
    s1 = mgr.active_session
    s1.title = "过期历史任务"
    s1.turn_count = 4
    s1.conversation_id = "stale_id"
    mgr.record_turn(s1, prompt="old q", answer="old a")

    ok, reason = mgr.remove_session(1)
    assert ok is True
    assert reason == "reset"
    assert s1.title == "主会话"
    assert s1.turn_count == 0
    assert s1.conversation_id == ""
    assert s1.transcript == []

    # Calling remove_session(1) again on an already-blank sole session returns False cleanly
    ok2, msg2 = mgr.remove_session(1)
    assert ok2 is False
    assert "空白" in msg2


def test_issue1_tasks_command_reconciles_stale_default_and_discovers_live_slots() -> None:
    """Running /tasks reconciles stale default session with live bridge state and discovers live slots."""
    mgr = TuiTaskManager(base_url="http://127.0.0.1:18765", token="tok")
    s1 = mgr.active_session
    s1.title = "不存在的旧历史任务"
    s1.turn_count = 5
    s1.conversation_id = "stale_conv_xyz"
    mgr.record_turn(s1, prompt="stale", answer="stale answer")

    s2 = mgr.create_session(title="当前任务", switch=True)
    assert s2 is not None
    s2.conversation_id = "live_conv_2"
    s2.turn_count = 1

    def _mock_transport(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/state":
            # Live primary tab is an empty New Chat
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "extension": {
                        "connected": True,
                        "conversation_id": "",
                        "conversation_title": "New Chat",
                        "url": "https://gemini.google.com/app",
                    },
                },
            )
        if request.url.path == "/api/slots":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "slots": [
                        {
                            "slot_id": "slot_0",
                            "is_primary": True,
                            "busy": False,
                            "session_key": "default",
                            "conversation_id": "",
                            "conversation_title": "New Chat",
                            "turn_count": 0,
                        },
                        {
                            "slot_id": "slot_1",
                            "is_primary": False,
                            "busy": False,
                            "session_key": "tui-2",
                            "conversation_id": "live_conv_2",
                            "conversation_title": "真实网页标题二",
                            "turn_count": 3,
                        },
                        {
                            "slot_id": "slot_2",
                            "is_primary": False,
                            "busy": False,
                            "session_key": "ext-agent",
                            "conversation_id": "live_conv_3",
                            "conversation_title": "外部并发任务",
                            "turn_count": 1,
                        },
                    ],
                },
            )
        return httpx.Response(200, json={"ok": True})

    buf = io.StringIO()
    console = Console(file=buf, force_terminal=False, width=120)
    with httpx.Client(transport=httpx.MockTransport(_mock_transport)) as client:
        handled = bridge_cli._handle_multitask_command(
            "/tasks",
            console=console,
            client=client,
            base_url="http://127.0.0.1:18765",
            task_manager=mgr,
            send_turn=lambda p: (0, ""),
            present_session=lambda s: None,
            prepare_prompt=lambda p: p,
            queued_attachments=[],
        )
    assert handled is True
    # Stale inactive default #1 was automatically dropped because slot_0 is empty New Chat!
    assert 1 not in mgr.sessions
    # Session #2 title and turn_count updated from live bridge slot
    assert mgr.sessions[2].title == "真实网页标题二"
    assert mgr.sessions[2].turn_count == 3
    # Live secondary slot 'ext-agent' was discovered
    keys = {s.session_key for s in mgr.list_sessions()}
    assert keys == {"tui-2", "ext-agent"}
    rendered = buf.getvalue()
    assert "不存在的旧历史任务" not in rendered
    assert "真实网页标题二" in rendered
    assert "外部并发任务" in rendered


def test_issue2_server_progress_forwards_include_turns_and_syncs_slot_meta() -> None:
    """GET /api/progress?include_turns=1&exact=1 returns all Web turns and syncs primary slot metadata."""
    srv.state.extensions.clear()
    srv.state.pending_requests.clear()
    srv.state.session.reset()
    srv.state.slot_pool = SlotPool(
        primary_lock=srv.state.turn_lock,
        primary_session=srv.state.session,
        session_factory=type(srv.state.session),
        max_slots=3,
    )

    class _FakeExt:
        ext_id = "ext_test"
        profile_id = "default"
        last_seen = 1.0
        editor_ready = True
        connected = True
        url = "https://gemini.google.com/app"
        conversation_id = ""
        conversation_title = ""
        active_model = "Thinking"
        thinking_level = "High"
        chat_mode = "Task"

    ext = _FakeExt()
    srv.state.extensions["ext_test"] = ext  # type: ignore[assignment]
    captured_reqs: List[Dict[str, Any]] = []

    async def _fake_send(e: Any, payload: Dict[str, Any], timeout_s: float = 30.0) -> Dict[str, Any]:
        captured_reqs.append(dict(payload))
        return {
            "ok": True,
            "source": "active_tab",
            "tabId": 101,
            "tabActive": True,
            "progress": {
                "ok": True,
                "url": "https://gemini.google.com/app/conv_web_99",
                "conversationId": "conv_web_99",
                "title": "网页实时对话",
                "phase": "completed",
                "isGenerating": False,
                "editorReady": True,
                "activeModel": "Thinking",
                "chatMode": "Task",
                "userTurnCount": 2,
                "responseCount": 2,
                "turns": [
                    {
                        "turnIndex": 1,
                        "userPrompt": "第一轮问题",
                        "thoughtHeader": "Thinking Process",
                        "thought": "步骤1\n步骤2",
                        "assistantReply": "第一轮完整回复",
                        "generatedFiles": [{"filename": "report.pdf", "fileType": "PDF"}],
                        "hasImages": 0,
                        "toolCards": [],
                        "status": "completed",
                    },
                    {
                        "turnIndex": 2,
                        "userPrompt": "第二轮问题",
                        "thoughtHeader": "",
                        "thought": "",
                        "assistantReply": "第二轮完整回复",
                        "generatedFiles": [],
                        "hasImages": 1,
                        "toolCards": ["Run command: pytest"],
                        "status": "completed",
                    },
                ],
            },
        }

    orig_send = srv.state.send_ext_request
    srv.state.send_ext_request = _fake_send  # type: ignore[method-assign]
    try:
        with TestClient(srv.app) as client:
            r = client.get(
                "/api/progress?full=1&exact=1&include_turns=1",
                headers={"x-goog-api-key": srv.state.token},
            )
            assert r.status_code == 200
            body = r.json()
            assert body["ok"] is True
            assert captured_reqs[0]["includeTurns"] is True
            assert captured_reqs[0]["exact"] is True
            assert len(body["turns"]) == 2
            assert body["turns"][0]["user_prompt"] == "第一轮问题"
            assert body["turns"][0]["assistant_reply"] == "第一轮完整回复"
            assert body["turns"][0]["generated_files"] == [{"filename": "report.pdf", "fileType": "PDF"}]
            assert body["turns"][1]["has_images"] == 1
            assert body["turns"][1]["tool_cards"] == ["Run command: pytest"]
            # Live DOM metadata was synced back to ext and session
            assert ext.conversation_id == "conv_web_99"
            assert srv.state.session.turn_count == 2
    finally:
        srv.state.send_ext_request = orig_send  # type: ignore[method-assign]
        srv.state.extensions.clear()


def test_issue2_cli_startup_and_sync_strictly_mirror_web_state_1_to_1(tmp_path: Path, monkeypatch) -> None:
    """CLI startup and /sync strictly replace stale local cache with exact 1:1 Web turns & live status."""
    ws_path = tmp_path / "ws_sync.json"

    # Seed stale local cache that disagrees with Web
    mgr_seed = TuiTaskManager(base_url="http://127.0.0.1:18765", token="tok")
    s1 = mgr_seed.active_session
    s1.title = "本地过期标题"
    s1.turn_count = 1
    s1.conversation_id = "conv_live_1"
    s1.conversation_url = "https://gemini.google.com/app/conv_live_1"
    mgr_seed.record_turn(s1, prompt="本地过期提问", answer="本地过期回答")
    save_workspace_state(ws_path, task_snapshot=mgr_seed.to_snapshot())

    output_buf = io.StringIO()
    monkeypatch.setattr(bridge_cli, "Console", lambda *a, **kw: Console(file=output_buf, force_terminal=False, width=120))
    monkeypatch.setattr(bridge_cli, "reap_stale_tty_clis", lambda: [])
    monkeypatch.setattr(bridge_cli, "install_windows_close_hook", lambda: None)
    monkeypatch.setattr(bridge_cli, "shutdown_all_processes", lambda: None)
    monkeypatch.setattr(bridge_cli, "start_background_update_check", lambda *a, **kw: None)
    monkeypatch.setattr(bridge_cli, "print_banner", lambda *a, **kw: None)

    progress_calls = {"n": 0}
    scripted_inputs = iter(["/sync", "/exit"])

    class FakePromptSession:
        def __init__(self, *a, **kw) -> None:
            pass

        def prompt(self, *a, **kw) -> str:
            return next(scripted_inputs)

    monkeypatch.setattr(bridge_cli, "PromptSession", FakePromptSession)

    def _mock_transport(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/state":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "config": {"pool": {"max_slots": 3}},
                    "extension": {
                        "connected": True,
                        "conversation_id": "conv_live_1",
                        "conversation_title": "网页真实标题",
                        "url": "https://gemini.google.com/app/conv_live_1",
                    },
                },
            )
        if request.url.path == "/api/slots/restore":
            return httpx.Response(200, json={"ok": True, "restored": True})
        if request.url.path == "/api/slots":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "slots": [
                        {
                            "slot_id": "slot_0",
                            "is_primary": True,
                            "busy": False,
                            "session_key": "default",
                            "conversation_id": "conv_live_1",
                            "conversation_title": "网页真实标题",
                            "turn_count": 2,
                        }
                    ],
                },
            )
        if request.url.path == "/api/progress":
            progress_calls["n"] += 1
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "source": "active_tab",
                    "phase": "waiting_approval" if progress_calls["n"] == 1 else "completed",
                    "is_generating": progress_calls["n"] == 1,
                    "conversation": {
                        "id": "conv_live_1",
                        "title": "网页真实标题",
                        "url": "https://gemini.google.com/app/conv_live_1",
                        "active_model": "Thinking",
                        "chat_mode": "Task",
                    },
                    "dom": {
                        "user_turn_count": 2,
                        "confirmation_cards": ["Allow running bash script?"] if progress_calls["n"] == 1 else [],
                        "page_error": None,
                    },
                    "turns": [
                        {
                            "turn_index": 1,
                            "user_prompt": "网页第一轮提问",
                            "thought_header": "Thought for 2s",
                            "thought": "分析代码",
                            "assistant_reply": "网页第一轮完整回复",
                            "generated_files": [{"filename": "summary.md", "fileType": "MD"}],
                            "has_images": 0,
                            "tool_cards": [],
                            "status": "completed",
                        },
                        {
                            "turn_index": 2,
                            "user_prompt": "网页第二轮提问",
                            "thought_header": "",
                            "thought": "",
                            "assistant_reply": "" if progress_calls["n"] == 1 else "网页第二轮最终完成回复",
                            "generated_files": [],
                            "has_images": 1 if progress_calls["n"] > 1 else 0,
                            "tool_cards": ["Tool: run_tests"],
                            "status": "waiting_approval" if progress_calls["n"] == 1 else "completed",
                        },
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
    # Stale local text must NOT appear; live Web turns and states MUST appear 1:1
    assert "本地过期提问" not in rendered
    assert "本地过期回答" not in rendered
    assert "网页真实标题" in rendered
    assert "网页第一轮提问" in rendered
    assert "网页第一轮完整回复" in rendered
    assert "summary.md" in rendered
    assert "Allow running bash script?" in rendered
    assert "网页第二轮最终完成回复" in rendered
    assert "包含 1 张图片" in rendered

    reloaded = load_workspace_state(ws_path)
    assert reloaded is not None
    saved_s1 = reloaded["tasks"]["sessions"][0]
    assert saved_s1["title"] == "网页真实标题"
    assert saved_s1["turn_count"] == 2
    assert len(saved_s1["transcript"]) == 2
    assert saved_s1["transcript"][1]["answer"] == "网页第二轮最终完成回复"


def test_issue2_extension_collect_conversation_progress_extracts_all_turns() -> None:
    """Node smoke test verifying bridge-dom.js collectConversationProgress({includeTurns: true}) extracts every turn."""
    script = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const source = fs.readFileSync('extension/src/content/bridge-dom.js', 'utf8');

function mkText(val) { return { nodeType: 3, nodeValue: val }; }
function mkEl(tag, text) {
  const el = {
    nodeType: 1,
    tagName: tag.toUpperCase(),
    className: '',
    innerText: text || '',
    textContent: text || '',
    childNodes: text ? [mkText(text)] : [],
    style: { display: 'block', visibility: 'visible', opacity: '1' },
    isConnected: true,
    getBoundingClientRect: () => ({ width: 100, height: 20, left: 0, top: 0 }),
    getAttribute: () => '',
    closest: () => null,
    querySelector: () => null,
    querySelectorAll: () => [],
  };
  return el;
}

const u1 = mkEl('user-query', 'Turn 1 user question');
const u2 = mkEl('user-query', 'Turn 2 user question');

const mc1 = mkEl('message-content', 'Turn 1 model answer');
const r1 = mkEl('model-response', '');
r1.querySelectorAll = (sel) => sel === 'message-content, .model-response-text' ? [mc1] : [];

const mc2 = mkEl('message-content', 'Turn 2 model answer');
const tc2 = mkEl('tool-call-card', 'Running search tool');
const r2 = mkEl('model-response', '');
r2.querySelectorAll = (sel) => {
  if (sel === 'message-content, .model-response-text') return [mc2];
  if (sel === 'tool-call-card, remy-confirmation-card-v2') return [tc2];
  return [];
};

let msgListener = null;
const ctx = {
  chrome: { runtime: { onMessage: { addListener(fn) { msgListener = fn; } }, sendMessage: () => Promise.resolve() } },
  window: { getComputedStyle: (el) => el.style, addEventListener() {} },
  document: {
    title: 'Multi Turn Chat - Google Gemini',
    querySelector: (sel) => sel.includes('user-query') ? u1 : null,
    querySelectorAll: (sel) => {
      if (sel.includes('user-query')) return [u1, u2];
      if (sel === 'model-response') return [r1, r2];
      return [];
    },
  },
  location: { href: 'https://gemini.google.com/app/conv123456', pathname: '/app/conv123456' },
  Node: { ELEMENT_NODE: 1, TEXT_NODE: 3 },
  setTimeout, clearTimeout, Date, Promise,
};
vm.runInNewContext(source, ctx);
let res = null;
msgListener({ type: 'BRIDGE_CONVERSATION_PROGRESS', payload: { includeTurns: true, exact: true } }, {}, (r) => { res = r; });
assert.strictEqual(res.ok, true);
assert.strictEqual(res.userTurnCount, 2);
assert.strictEqual(res.responseCount, 2);
assert.ok(Array.isArray(res.turns));
assert.strictEqual(res.turns.length, 2);
assert.strictEqual(res.turns[0].userPrompt, 'Turn 1 user question');
assert.strictEqual(res.turns[0].assistantReply, 'Turn 1 model answer');
assert.strictEqual(res.turns[1].userPrompt, 'Turn 2 user question');
assert.strictEqual(res.turns[1].assistantReply, 'Turn 2 model answer');
assert.strictEqual(JSON.stringify(res.turns[1].toolCards), JSON.stringify(['Running search tool']));
console.log('MULTI_TURN_DOM_OK');
"""
    proc = subprocess.run(
        ["node", "-e", script],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "MULTI_TURN_DOM_OK" in proc.stdout


def test_restore_drops_duplicate_placeholder_turns_from_old_snapshots() -> None:
    """One real turn used to be saved as several prompt-only shells, so history repeated itself."""
    prompt = "https://github.com/mingzi206-gh/GemBridge/blob/main/README_zh.md， 这个项目对我本地部署有什么要求？"
    snapshot = {
        "active_index": 1,
        "next_session_index": 2,
        "sessions": [
            {
                "index": 1,
                "title": "GemBridge 本地部署需求分析",
                "turn_count": 4,
                "conversation_id": "ba84c3b0fd8ecf60",
                "transcript": [
                    {
                        "prompt": prompt,
                        "answer": "部署 GemBridge 的本地门槛很低。",
                        "thought_steps": ["step"],
                        "status": "done",
                    },
                    {"prompt": prompt, "answer": "", "status": "empty"},
                    {"prompt": prompt, "answer": "", "status": "empty"},
                    {"prompt": prompt, "answer": "", "status": "done"},
                ],
            }
        ],
    }
    manager = TuiTaskManager(base_url="http://127.0.0.1:1", token="t")
    assert manager.restore_from_snapshot(snapshot) is True
    transcript = manager.active_session.transcript
    assert len(transcript) == 1, [e.get("prompt") for e in transcript]
    assert transcript[0]["answer"].startswith("部署 GemBridge")


def test_user_prompt_duplicated_by_page_markup_is_collapsed() -> None:
    """Gemini renders a user message twice inside one user-query, so innerText repeats it."""
    from pathlib import Path as _Path

    script = _Path(tempfile.mkdtemp()) / "prompt_dedupe_probe.cjs"
    script.write_text(
        """
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const src = fs.readFileSync(path.join(process.cwd(), 'extension/src/content/bridge-dom.js'), 'utf8');
const text = 'ask about deployment requirements';
function el(tag, txt) {
  return { nodeType: 1, tagName: tag.toUpperCase(), isConnected: true, hidden: false, className: '',
    innerText: txt, textContent: txt, parentElement: null, childNodes: [],
    style: { display: 'block', visibility: 'visible', opacity: '1' }, attrs: {},
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getBoundingClientRect() { return { left: 0, top: 0, width: 300, height: 80 }; },
    closest() { return null; }, contains(o) { return o === this; },
    querySelectorAll() { return []; }, querySelector() { return null; },
    focus() {}, click() {}, dispatchEvent() { return true; }, cloneNode() { return el(tag, txt); } };
}
const uq = el('user-query', text + '\\n\\n' + text);
const resp = el('model-response', 'answer');
const doc = {
  querySelectorAll(sel) {
    if (sel.startsWith('user-query')) return [uq];
    if (sel === 'model-response') return [resp];
    return [];
  },
  querySelector(sel) {
    if (sel.startsWith('user-query')) return uq;
    if (sel === 'model-response') return resp;
    return null;
  },
};
const ctx = { chrome: { runtime: { onMessage: { addListener() {} } } }, window: { getComputedStyle: (e) => e.style },
  document: doc, location: { href: 'https://gemini.google.com/app/x' }, Node: { ELEMENT_NODE: 1, TEXT_NODE: 3 },
  setTimeout() {}, setInterval() {}, clearInterval() {} };
vm.runInNewContext(src, ctx);
const p = ctx.GeminiBridgeDOM.collectConversationProgress({ exact: true, includeTurns: true });
process.stdout.write(JSON.stringify(p.turns[0].userPrompt));
        """.strip(),
        encoding="utf-8",
    )
    try:
        out = subprocess.run(["node", str(script)], capture_output=True, text=True, timeout=60, cwd=str(_Path(__file__).resolve().parent.parent))
        assert out.returncode == 0, out.stderr
        assert json.loads(out.stdout) == "ask about deployment requirements"
    finally:
        script.unlink(missing_ok=True)


def test_transcript_deduplicates_repeated_turns():
    mgr = TuiTaskManager(base_url="http://127.0.0.1:18765", token="tok")
    sess = mgr.active_session
    mgr.record_turn(sess, prompt="@Gembridge 提交并推送吧", answer="已提交")
    # Same turn recorded again with @ stripped or extra whitespace should update in place, not duplicate
    mgr.record_turn(sess, prompt="Gembridge   提交并推送吧", answer="已提交")
    assert len(sess.transcript) == 1

    # apply_web_snapshot should also collapse consecutive duplicate turns
    report = {
        "ok": True,
        "source": "active_tab",
        "phase": "completed",
        "conversation": {"id": "conv_dedup", "url": "https://gemini.google.com/app/conv_dedup", "title": "Dedup"},
        "dom": {"user_turn_count": 2},
        "turns": [
            {"user_prompt": "@Gembridge 提交并推送吧", "assistant_reply": "已提交", "status": "completed"},
            {"user_prompt": "Gembridge 提交并推送吧", "assistant_reply": "已提交", "status": "completed"},
            {"user_prompt": "下一轮问题", "assistant_reply": "下一轮回答", "status": "completed"},
        ],
    }
    assert mgr.apply_web_snapshot(sess, report) is True
    assert len(sess.transcript) == 2
    assert sess.transcript[1]["prompt"] == "下一轮问题"

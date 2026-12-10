"""Regression tests for the audit findings fixed in the backend core.

Covers: Companion cookie issuance, strict-mode read auth, media-open extension
whitelist, browser-exe trust boundary, slot-scoped handoff, slot reap claims,
profile-switch slot teardown, turn/stop --all scoping, and OpenAI tool_calls
preservation.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi.testclient import TestClient

from bridge import server as srv
from bridge.core import auth as core_auth
from bridge.media_store import MediaStore
from bridge.protocols.openai_chat import openai_chat_to_gemini_body
from rich.console import Console
from bridge.slot_pool import SlotPool


# --------------------------------------------------------------------- H1 cookie


def test_get_root_does_not_issue_cookie_in_strict_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(srv.state.config, "strict_local_api_auth", True)
    with TestClient(srv.app) as client:
        resp = client.get("/")
        assert resp.status_code == 200
        assert core_auth.COMPANION_COOKIE_NAME not in resp.headers.get("set-cookie", "")


def test_get_root_does_not_issue_cookie_on_non_loopback_bind(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(srv.state.config, "host", "0.0.0.0")
    with TestClient(srv.app) as client:
        resp = client.get("/")
        assert core_auth.COMPANION_COOKIE_NAME not in resp.headers.get("set-cookie", "")


def test_get_root_does_not_issue_cookie_to_rebound_host_header() -> None:
    with TestClient(srv.app) as client:
        resp = client.get("/", headers={"host": "evil.example.com"})
        assert core_auth.COMPANION_COOKIE_NAME not in resp.headers.get("set-cookie", "")


def test_get_root_still_issues_cookie_for_loopback_ui() -> None:
    with TestClient(srv.app) as client:
        resp = client.get("/", headers={"host": "127.0.0.1:18765"})
        assert core_auth.COMPANION_COOKIE_NAME in resp.headers.get("set-cookie", "")
        assert "httponly" in resp.headers["set-cookie"].lower()


def test_companion_session_login_requires_token() -> None:
    token = srv.state.token
    with TestClient(srv.app) as client:
        assert client.post("/api/companion/session").status_code == 401
        assert client.post("/api/companion/session", headers={"x-goog-api-key": "nope"}).status_code == 401
        ok = client.post("/api/companion/session", headers={"x-goog-api-key": token})
        assert ok.status_code == 200
        assert core_auth.COMPANION_COOKIE_NAME in ok.headers.get("set-cookie", "")


# ------------------------------------------------------- M1 strict read endpoints


@pytest.mark.parametrize("path", ["/api/state", "/api/media", "/api/progress", "/api/live"])
def test_strict_mode_requires_auth_on_read_endpoints(monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    monkeypatch.setitem(srv.state.config, "strict_local_api_auth", True)
    with TestClient(srv.app) as client:
        assert client.get(path).status_code == 401
        assert client.get(path, headers={"x-goog-api-key": srv.state.token}).status_code == 200


def test_read_endpoints_stay_open_on_default_loopback_bind() -> None:
    with TestClient(srv.app) as client:
        assert client.get("/api/state").status_code == 200
        assert client.get("/api/media").status_code == 200


# ------------------------------------------------------------- H2 media open


def test_media_store_refuses_to_open_executable_payloads(tmp_path: Path) -> None:
    store = MediaStore(tmp_path)
    (tmp_path / "evil.bat").write_text("@echo off\n", encoding="utf-8")
    (tmp_path / "evil.ps1").write_text("Write-Host pwned\n", encoding="utf-8")
    (tmp_path / "ok.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (tmp_path / "doc.pdf").write_bytes(b"%PDF-1.4\n")

    for bad in ("evil.bat", "evil.ps1"):
        assert store.resolve_safe_path(bad) is not None
        assert store.resolve_openable_path(bad) is None
    for good in ("ok.png", "doc.pdf"):
        assert store.resolve_openable_path(good) is not None


def test_media_open_endpoint_rejects_scripts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = MediaStore(tmp_path)
    (tmp_path / "evil.cmd").write_text("@echo off\n", encoding="utf-8")
    monkeypatch.setattr(srv.state, "media_store", store)

    opened: List[Path] = []
    monkeypatch.setattr(srv, "open_local_path", lambda p: (opened.append(p), (True, ""))[1])

    with TestClient(srv.app) as client:
        resp = client.post("/api/media/open", json={"filename": "evil.cmd"})
        assert resp.status_code == 400
        assert opened == []


# ------------------------------------------------- H2 launch_browser trust boundary


@pytest.mark.parametrize(
    "exe,expected",
    [
        (r"C:\Program Files\Google\Chrome\Application\chrome.exe", True),
        (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe", True),
        (r"C:\Users\Bob\AppData\Local\Google\Chrome\Application\chrome.exe", True),
        ("C:/Program Files/Google/Chrome/Application/chrome.exe", True),
        (r"C:\Temp\msedge.exe", False),
        (r"C:\Program Files\Google\Chrome\Application\sub\chrome.exe", False),
        (r"C:\Program Files\Google\Chrome\Application\..\..\Temp\chrome.exe", False),
        (r"\\attacker\share\msedge.exe", False),
        ("", False),
    ],
)
def test_browser_exe_must_live_in_trusted_install_dir(exe: str, expected: bool) -> None:
    assert srv._is_trusted_browser_exe_path(exe) is expected


# ------------------------------------------------------------- H3 slot handoff


class _FakeWS:
    def __init__(self) -> None:
        self.sent: List[Dict[str, Any]] = []

    async def send_text(self, raw: str) -> None:
        self.sent.append(json.loads(raw))


def test_handoff_from_secondary_slot_never_touches_primary(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    pool = SlotPool(
        primary_lock=asyncio.Lock(),
        primary_session=srv.SessionMetrics(turn_count=5),
        session_factory=srv.SessionMetrics,
        max_slots=3,
    )
    secondary = pool.slots["slot_0"]
    reservation = pool.reserve("agent-a")
    secondary = reservation.slot
    assert secondary is not None and not secondary.is_primary
    secondary.session.turn_count = 9
    secondary.tab_id = 4242
    monkeypatch.setattr(srv.state, "slot_pool", pool)
    monkeypatch.setattr(srv.state, "turn_lock", pool.primary.lock)
    monkeypatch.setattr(srv.state, "session", pool.primary.session)
    monkeypatch.setattr(srv, "HANDOFFS_DIR", tmp_path)

    fake_ws = _FakeWS()
    ext = srv.ExtensionConnection(ws=fake_ws, client_id="ext_a", profile_id="default")

    async def fake_send_ext_request(_ext: Any, payload: Dict[str, Any], timeout_s: float = 20.0) -> Dict[str, Any]:
        return {"ok": True, "url": "https://gemini.google.com/app/fresh"}

    monkeypatch.setattr(srv.state, "send_ext_request", fake_send_ext_request)

    async def fake_execute_web_turn(*_a: Any, **kwargs: Any):
        assert kwargs.get("slot") is secondary, "handoff summary must run in the calling slot"
        yield {"kind": "delta", "text": "brief"}
        yield {"kind": "done", "final_text": "brief"}

    monkeypatch.setattr(srv, "execute_web_turn", fake_execute_web_turn)

    async def _run() -> tuple[bool, str, str]:
        return await srv.perform_handoff(ext, secondary)

    ok, summary, path = asyncio.run(_run())
    assert ok and summary == "brief" and path
    # The brief lands on the secondary slot's session, never the primary one.
    assert secondary.session.pending_handoff_brief == "brief"
    assert pool.primary.session.pending_handoff_brief == ""
    assert pool.primary.session.turn_count == 5
    # The secondary slot's tab is targeted and its conversation binding is reset.
    assert secondary.conversation_id == ""
    assert secondary.url == "https://gemini.google.com/app/fresh"


# ------------------------------------------------------------- M2/M3 slot races


def test_cancelled_slot_window_open_clears_stale_tab_binding(monkeypatch: pytest.MonkeyPatch) -> None:
    pool = SlotPool(
        primary_lock=asyncio.Lock(),
        primary_session=srv.SessionMetrics(),
        session_factory=srv.SessionMetrics,
        max_slots=3,
    )
    slot = pool.reserve("agent-b").slot
    assert slot is not None
    slot.tab_id = 999
    slot.window_id = 888
    slot.url = "https://gemini.google.com/app/old"
    monkeypatch.setattr(srv.state, "slot_pool", pool)

    async def boom(*_a: Any, **_kw: Any) -> Any:
        raise asyncio.CancelledError()

    monkeypatch.setattr(srv.state, "send_ext_request", boom)
    ext = srv.ExtensionConnection(ws=_FakeWS(), client_id="ext_b", profile_id="default")

    async def _run() -> None:
        with pytest.raises(asyncio.CancelledError):
            await srv._ensure_slot_window(ext, slot, new_chat=True)

    asyncio.run(_run())
    assert slot.tab_id is None
    assert slot.window_id is None
    assert slot.url == ""


def test_reap_claim_is_exclusive_and_blocks_new_reservations() -> None:
    pool = SlotPool(
        primary_lock=asyncio.Lock(),
        primary_session=srv.SessionMetrics(),
        session_factory=srv.SessionMetrics,
        max_slots=2,
    )
    slot = pool.reserve("agent-c").slot
    assert slot is not None
    slot.last_used_at = 0.0

    assert pool.try_claim_for_reap(slot) is True
    # A claimed slot is busy: a second claim and a new reservation must both fail.
    assert pool.try_claim_for_reap(slot) is False
    assert pool.reserve("agent-c").busy_reason.startswith("session_busy:")
    assert pool.reserve("agent-d").busy_reason.startswith("pool_exhausted:")

    pool.release_secondary_slot(slot.slot_id, claimed=True)
    assert pool.get_slot(slot.slot_id) is None


def test_finish_reap_claim_restores_availability() -> None:
    pool = SlotPool(
        primary_lock=asyncio.Lock(),
        primary_session=srv.SessionMetrics(),
        session_factory=srv.SessionMetrics,
        max_slots=2,
    )
    slot = pool.reserve("agent-e").slot
    assert slot is not None
    assert pool.try_claim_for_reap(slot) is True
    pool.finish_reap_claim(slot)
    assert slot.busy is False
    assert pool.reserve("agent-e").slot is slot


def test_close_slot_endpoint_refuses_busy_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    pool = SlotPool(
        primary_lock=asyncio.Lock(),
        primary_session=srv.SessionMetrics(),
        session_factory=srv.SessionMetrics,
        max_slots=2,
    )
    slot = pool.reserve("agent-f").slot
    assert slot is not None
    monkeypatch.setattr(srv.state, "slot_pool", pool)

    async def _run() -> int:
        await slot.lock.acquire()
        try:
            resp = await srv.api_close_slot(slot.slot_id, _FakeRequest())
            return resp.status_code
        finally:
            slot.lock.release()

    assert asyncio.run(_run()) == 409


class _FakeRequest:
    """Minimal Request stand-in for direct endpoint calls."""

    headers: Dict[str, str] = {}
    cookies: Dict[str, str] = {}
    query_params: Dict[str, str] = {}
    client = None

    def __init__(self) -> None:
        self.headers = {"x-goog-api-key": srv.state.token}


# ------------------------------------------------------------- M4 profile switch


def test_profile_switch_blocked_by_busy_secondary_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    pool = SlotPool(
        primary_lock=asyncio.Lock(),
        primary_session=srv.SessionMetrics(),
        session_factory=srv.SessionMetrics,
        max_slots=3,
    )
    slot = pool.reserve("agent-g").slot
    assert slot is not None
    slot.tab_id = 777
    monkeypatch.setattr(srv.state, "slot_pool", pool)
    monkeypatch.setattr(srv.state, "turn_lock", pool.primary.lock)
    monkeypatch.setattr(srv.state, "session", pool.primary.session)
    monkeypatch.setitem(srv.state.config, "profiles", {"active": "default", "items": {"default": {}, "work": {}}})

    with TestClient(srv.app) as client:
        async def _hold() -> None:
            await slot.lock.acquire()

        async def _release() -> None:
            slot.lock.release()

        # Acquire the secondary lock from the running loop used by TestClient.
        client.portal.call(_hold)  # type: ignore[attr-defined]
        try:
            resp = client.post("/api/profiles/switch", json={"id": "work", "launch": False})
            assert resp.status_code == 409
            assert "background sessions" in resp.json()["detail"]
        finally:
            client.portal.call(_release)  # type: ignore[attr-defined]


def test_profile_switch_purges_secondary_slots(monkeypatch: pytest.MonkeyPatch) -> None:
    pool = SlotPool(
        primary_lock=asyncio.Lock(),
        primary_session=srv.SessionMetrics(),
        session_factory=srv.SessionMetrics,
        max_slots=3,
    )
    slot = pool.reserve("agent-h").slot
    assert slot is not None
    slot.tab_id = 555
    monkeypatch.setattr(srv.state, "slot_pool", pool)
    monkeypatch.setattr(srv.state, "turn_lock", pool.primary.lock)
    monkeypatch.setattr(srv.state, "session", pool.primary.session)
    monkeypatch.setitem(srv.state.config, "profiles", {"active": "default", "items": {"default": {}, "work": {}}})

    with TestClient(srv.app) as client:
        resp = client.post("/api/profiles/switch", json={"id": "work", "launch": False})
        assert resp.status_code == 200
    assert pool.get_slot(slot.slot_id) is None
    assert list(pool.slots) == ["slot_0"]


# ------------------------------------------------------------- M5 turn/stop all


def test_stop_all_scopes_stop_to_every_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    pool = SlotPool(
        primary_lock=asyncio.Lock(),
        primary_session=srv.SessionMetrics(),
        session_factory=srv.SessionMetrics,
        max_slots=3,
    )
    secondary = pool.reserve("agent-i").slot
    assert secondary is not None
    secondary.tab_id = 3141
    monkeypatch.setattr(srv.state, "slot_pool", pool)
    monkeypatch.setattr(srv.state, "turn_lock", pool.primary.lock)
    monkeypatch.setattr(srv.state, "session", pool.primary.session)

    sent: List[Dict[str, Any]] = []

    async def fake_send_ext_request(_ext: Any, payload: Dict[str, Any], timeout_s: float = 5.0) -> Dict[str, Any]:
        sent.append(dict(payload))
        return {"clickedStop": True}

    monkeypatch.setattr(srv.state, "send_ext_request", fake_send_ext_request)
    monkeypatch.setattr(
        srv.state,
        "get_active_extension",
        lambda: srv.ExtensionConnection(ws=_FakeWS(), client_id="ext_i", profile_id="default"),
    )

    with TestClient(srv.app) as client:
        resp = client.post("/api/turn/stop", json={"all": True}, headers={"x-goog-api-key": srv.state.token})
        assert resp.status_code == 200
        assert resp.json()["slot_id"] == "all"

    stop_payloads = [p for p in sent if p.get("type") == "STOP_TURN"]
    assert len(stop_payloads) == len(pool.slots)
    scoped = [p for p in stop_payloads if p.get("tabId")]
    assert scoped and scoped[0]["tabId"] == 3141


# ------------------------------------------------------ L1 OpenAI tool_calls


def test_openai_assistant_tool_calls_with_null_content_are_preserved() -> None:
    body = {
        "messages": [
            {"role": "user", "content": "read the file"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": '{"path":"a.txt"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "name": "read_file", "content": "hello"},
        ]
    }
    out = openai_chat_to_gemini_body(body)
    roles = [c["role"] for c in out["contents"]]
    assert roles == ["user", "model", "user"], "assistant tool_calls turn must not be dropped"
    model_text = out["contents"][1]["parts"][0]["text"]
    assert "read_file" in model_text and "a.txt" in model_text


def test_openai_assistant_with_text_and_tool_calls_keeps_text_only() -> None:
    body = {
        "messages": [
            {
                "role": "assistant",
                "content": "Sure, reading now.",
                "tool_calls": [{"function": {"name": "read_file", "arguments": "{}"}}],
            }
        ]
    }
    out = openai_chat_to_gemini_body(body)
    assert out["contents"][0]["parts"] == [{"text": "Sure, reading now."}]


# ------------------------------------------------------------- L2 ws credential


def test_ws_companion_requires_credentials_in_strict_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(srv.state.config, "strict_local_api_auth", True)
    with TestClient(srv.app) as client:
        from starlette.websockets import WebSocketDisconnect

        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/ws/companion"):
                pass
        # A ?token= query is accepted.
        with client.websocket_connect(f"/ws/companion?token={srv.state.token}") as ws:
            msg = ws.receive_json()
            assert msg["type"] == "STATE"


# ------------------------------------------------- L3 updater offline opt-out


def test_cached_update_status_honours_local_config_opt_out(tmp_path: Path) -> None:
    """Offline (config=None) callers must still respect config.json check_updates=false."""
    import json as _json

    from bridge.features.updater import read_cached_update_status

    (tmp_path / "config.json").write_text(_json.dumps({"check_updates": False}), encoding="utf-8")
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "update_check.json").write_text(
        _json.dumps({"latest_version": "99.9.9", "checked_at": 1}), encoding="utf-8"
    )

    res = read_cached_update_status(tmp_path, current_version="1.0.0", config=None)
    assert res is not None
    assert res.disabled is True
    assert res.has_update is False


def test_cached_update_status_still_reports_update_without_opt_out(tmp_path: Path) -> None:
    import json as _json

    from bridge.features.updater import read_cached_update_status

    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "update_check.json").write_text(
        _json.dumps({"latest_version": "99.9.9", "checked_at": 1}), encoding="utf-8"
    )
    res = read_cached_update_status(tmp_path, current_version="1.0.0", config=None)
    assert res is not None and res.has_update is True and res.disabled is False


# ------------------------------------------------- L4 goal list with empty objective


def test_goal_list_renders_empty_objective_without_indexerror(tmp_path: Path) -> None:
    """/goal list sliced objective.splitlines()[0], raising IndexError for an empty objective."""
    from rich.console import Console

    from bridge.features.goal_runner import GoalConfig, GoalState, save_goal_state
    from bridge.features.router import FeatureRouter

    goals_dir = tmp_path / "goals"
    state = GoalState(goal_id="goal_empty", objective="", cwd=str(tmp_path), config=GoalConfig())
    save_goal_state(goals_dir, state)

    router = FeatureRouter(project_root=tmp_path, cwd=tmp_path)
    router.goals_dir = goals_dir
    console = Console(record=True)
    handled, prompt = router.handle_command(
        "/goal list",
        console,
        None,  # type: ignore[arg-type]
        "http://127.0.0.1:18765",
        lambda _p: (0, ""),
        lambda: {},
    )
    assert handled is True and prompt is None
    assert "goal_empty" in console.export_text()


# ------------------------------------------------- L5 /new <prompt> resets memory


def test_new_with_inline_prompt_still_resets_session_memory(tmp_path: Path) -> None:
    """/new <prompt> used to keep the previous conversation's GEMINI.md injection flag."""
    from bridge.features.router import FeatureRouter

    router = FeatureRouter(project_root=tmp_path, cwd=tmp_path)
    router._memory_injected_for_session = True
    router.preprocess_prompt("/new explain this repo", Console())
    assert router._memory_injected_for_session is False

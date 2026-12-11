"""Regression tests for the 2026-12-11 review. Stubs only — no browser, no account."""

from __future__ import annotations

import io
import threading
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect


def test_non_active_profile_does_not_evict_the_active_extension(monkeypatch) -> None:
    from bridge import server as srv

    profiles = dict(srv.state.config.get("profiles") or {})
    profiles["active"] = "pro2"
    profiles["items"] = {"pro2": {"label": "A"}, "default": {"label": "B"}}
    monkeypatch.setitem(srv.state.config, "profiles", profiles)
    srv.state.extensions.clear()
    token = srv.state.token

    with TestClient(srv.app) as client:
        with client.websocket_connect(f"/ws/extension?token={token}&profileId=pro2") as active:
            active_id = next(iter(srv.state.extensions))
            with pytest.raises(WebSocketDisconnect) as exc:
                with client.websocket_connect(f"/ws/extension?token={token}&profileId=default") as other:
                    other.receive_json()
            assert exc.value.code == 4003
            assert list(srv.state.extensions) == [active_id]
            assert srv.state.get_active_extension() is not None
            active.send_json({"type": "PING"})
            assert active.receive_json()["type"] == "PONG"
    srv.state.extensions.clear()


def test_hello_cannot_rewrite_profile_identity(monkeypatch) -> None:
    from bridge import server as srv

    profiles = dict(srv.state.config.get("profiles") or {})
    profiles["active"] = "pro2"
    profiles["items"] = {"pro2": {"label": "A"}}
    monkeypatch.setitem(srv.state.config, "profiles", profiles)
    srv.state.extensions.clear()
    token = srv.state.token

    with TestClient(srv.app) as client:
        with client.websocket_connect(f"/ws/extension?token={token}&profileId=pro2") as ws:
            ws.send_json({"type": "HELLO", "profileId": "not-a-configured-account"})
            ws.send_json({"type": "PING"})
            assert ws.receive_json()["type"] == "PONG"
            ext = srv.state.get_active_extension()
            assert ext is not None
            assert ext.profile_id == "pro2"
    srv.state.extensions.clear()


def test_concurrent_extension_handshakes_leave_one_socket(monkeypatch) -> None:
    from bridge import server as srv

    profiles = dict(srv.state.config.get("profiles") or {})
    profiles["active"] = "pro2"
    profiles["items"] = {"pro2": {"label": "A"}}
    monkeypatch.setitem(srv.state.config, "profiles", profiles)
    srv.state.extensions.clear()
    token = srv.state.token
    seen = []

    def connect() -> None:
        with TestClient(srv.app) as client:
            try:
                with client.websocket_connect(f"/ws/extension?token={token}&profileId=pro2") as ws:
                    seen.append(len(srv.state.extensions))
                    ws.send_json({"type": "PING"})
                    ws.receive_json()
            except Exception:
                seen.append(-1)

    threads = [threading.Thread(target=connect) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=8)
    assert seen, "no handshake completed"
    assert all(n <= 1 for n in seen), seen
    srv.state.extensions.clear()


def test_switch_launch_failure_does_not_drop_the_current_extension(monkeypatch) -> None:
    from bridge import server as srv
    from bridge.core.models import ExtensionConnection

    profiles = dict(srv.state.config.get("profiles") or {})
    profiles["active"] = "pro2"
    profiles["items"] = {"pro2": {"label": "A"}, "work": {"label": "B"}}
    monkeypatch.setitem(srv.state.config, "profiles", profiles)
    srv.state.extensions.clear()

    class FakeWS:
        def __init__(self) -> None:
            self.closed = []

        async def close(self, code=1000, reason=""):
            self.closed.append(code)

        async def send_text(self, _raw):
            return None

    ws = FakeWS()
    srv.state.extensions["ext_old"] = ExtensionConnection(ws=ws, client_id="ext_old", profile_id="pro2")

    class _Failed:
        returncode = 1
        stdout = ""
        stderr = "another account is already running"

    monkeypatch.setattr(srv.subprocess, "run", lambda *a, **k: _Failed())
    monkeypatch.setattr("bridge.wsl_proc.is_wsl", lambda: True)

    with TestClient(srv.app) as client:
        resp = client.post("/api/profiles/switch", json={"id": "work", "launch": True})
    assert resp.status_code == 404
    assert "ext_old" in srv.state.extensions
    assert ws.closed == []
    assert srv.state.config["profiles"]["active"] == "pro2"
    srv.state.extensions.clear()


def test_sdk_ask_returns_nonzero_on_quota_marker(monkeypatch) -> None:
    from bridge import sdk

    marker = "**Gemini Web Error (`quota_limit`):** limit"

    class Fake:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def ask(self, prompt, model="gemini-web", stream=False):
            return marker

    monkeypatch.setattr(sdk, "GeminiBridgeClient", Fake)
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = sdk.main(["ask", "hello"])
    assert rc == sdk.EXIT_REMOTE_ERROR
    assert "quota_limit" in buf.getvalue()


def test_dash_p_goal_is_not_sent(monkeypatch) -> None:
    from bridge import cli

    sent = []
    monkeypatch.setattr(cli, "stream_plain", lambda *a, **k: sent.append(a[3]) or 0)
    monkeypatch.setattr(cli, "load_connection", lambda: ("http://127.0.0.1:9", "tok"))
    monkeypatch.setattr("sys.argv", ["gwb", "-p", "/goal do something"])
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    err = io.StringIO()
    with redirect_stderr(err):
        rc = cli.main()
    assert rc == 0
    assert sent == []
    assert "已移除" in err.getvalue()


def test_ctrl_c_in_stream_plain_stops_the_turn() -> None:
    from bridge import cli

    class Boom:
        def __init__(self) -> None:
            self.posts = []

        def stream(self, *a, **k):
            raise KeyboardInterrupt()

        def post(self, url, timeout=None):
            self.posts.append(url)
            return SimpleNamespace(status_code=200)

    client = Boom()
    rc = cli.stream_plain(client, "http://127.0.0.1:9", "tok", "hello", expand_mentions=False)
    assert rc == 130
    assert client.posts == ["http://127.0.0.1:9/api/turn/stop"]


def test_launcher_refuses_to_open_a_different_profile(tmp_path) -> None:
    import json
    from bridge import wsl_launcher as wl

    (tmp_path / "config.json").write_text(
        json.dumps({"profiles": {"active": "pro2", "items": {"pro2": {"label": "only"}}}}),
        encoding="utf-8",
    )
    rc = wl.cmd_start_engine(tmp_path, profile="work", quiet=True)
    assert rc == 1


def test_cannot_add_or_switch_a_second_account(monkeypatch) -> None:
    from bridge import server as srv

    profiles = dict(srv.state.config.get("profiles") or {})
    profiles["active"] = "pro2"
    profiles["items"] = {"pro2": {"label": "only"}}
    monkeypatch.setitem(srv.state.config, "profiles", profiles)

    with TestClient(srv.app) as client:
        added = client.post("/api/profiles/add", json={"id": "work", "label": "other"})
        switched = client.post("/api/profiles/switch", json={"id": "work", "launch": True})
    assert added.status_code == 404
    assert switched.status_code == 404
    assert srv.state.config["profiles"]["items"].keys() == {"pro2"}
    assert srv.state.config["profiles"]["active"] == "pro2"


def test_tui_session_keys_do_not_collide_and_respect_the_cap() -> None:
    from bridge.tui_tasks import TuiTaskManager

    mgr = TuiTaskManager(base_url="http://x", token="t", primary_session_key="tui-2", max_sessions=3)
    created = mgr.create_session()
    assert created is not None
    assert created.session_key != "tui-2"
    assert mgr.create_session() is not None
    assert mgr.create_session() is None
    keys = [s.session_key for s in mgr.sessions.values()]
    assert len(keys) == len(set(keys))

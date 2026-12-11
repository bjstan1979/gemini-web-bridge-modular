"""Regression tests for cloud audit security and reliability fixes."""

from __future__ import annotations

import asyncio
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from bridge import server as srv
from bridge import wsl_proc


# ---------------------------------------------------------------------------
# 1. /api/wsl/win-op strict parameter validation
# ---------------------------------------------------------------------------


def test_wsl_win_op_rejects_arbitrary_exec_and_cross_profile_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profiles_root = r"C:\Users\Alice\AppData\Local\gemini-web-bridge-cli\profiles\proj123"
    media_win_root = r"C:\Users\Alice\gwb\media"

    monkeypatch.setattr(wsl_proc, "is_wsl", lambda: True)
    monkeypatch.setattr(
        wsl_proc,
        "resolve_wsl_windows_profiles_root",
        lambda _root, _cfg="": profiles_root,
    )
    monkeypatch.setattr(wsl_proc, "find_wsl_windows_browser_pids", lambda **_k: [])
    monkeypatch.setattr(wsl_proc, "wsl_to_windows_path", lambda _p: media_win_root)
    monkeypatch.setattr(
        srv.state,
        "config",
        {**srv.state.config, "host": "127.0.0.1", "port": 18765, "profiles": {"active": "default", "items": {"default": {}}}},
    )

    forwarded: list[dict] = []
    monkeypatch.setattr(
        wsl_proc.get_win_worker(),
        "request",
        lambda payload: forwarded.append(payload) or {"ok": True},
    )

    headers = {"x-goog-api-key": srv.state.token}
    with TestClient(srv.app) as client:
        # Arbitrary executable in launch_browser -> 400
        r = client.post(
            "/api/wsl/win-op",
            json={
                "op": "launch_browser",
                "exe": r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
                "profile_dir": profiles_root + r"\default",
                "args": ["-Command", "whoami"],
            },
            headers=headers,
        )
        assert r.status_code == 400

        # Traversal in profile_dir -> 400
        r = client.post(
            "/api/wsl/win-op",
            json={
                "op": "launch_browser",
                "exe": r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                "profile_dir": profiles_root + r"\..\..\other",
                "args": [],
            },
            headers=headers,
        )
        assert r.status_code == 400

        # Invalid window_style -> 400
        r = client.post(
            "/api/wsl/win-op",
            json={
                "op": "launch_browser",
                "exe": r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                "profile_dir": profiles_root + r"\default",
                "window_style": "Normal; calc",
                "args": [],
            },
            headers=headers,
        )
        assert r.status_code == 400

        # Mismatched --user-data-dir in args -> 400
        r = client.post(
            "/api/wsl/win-op",
            json={
                "op": "launch_browser",
                "exe": r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                "profile_dir": profiles_root + r"\default",
                "args": [r"--user-data-dir=C:\Users\Alice\evil"],
            },
            headers=headers,
        )
        assert r.status_code == 400

        # Valid launch_browser -> 200
        r = client.post(
            "/api/wsl/win-op",
            json={
                "op": "launch_browser",
                "exe": r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                "profile_dir": profiles_root + r"\default",
                "window_style": "Minimized",
                "args": ["--no-first-run"],
            },
            headers=headers,
        )
        assert r.status_code == 200
        assert r.json() == {"ok": True}

        # Broad stop_browsers outside project root -> 400
        r = client.post(
            "/api/wsl/win-op",
            json={"op": "stop_browsers", "profiles_root": r"C:\\"},
            headers=headers,
        )
        assert r.status_code == 400

        # Exact project profiles_root -> 200
        r = client.post(
            "/api/wsl/win-op",
            json={"op": "stop_browsers", "profiles_root": profiles_root},
            headers=headers,
        )
        assert r.status_code == 200

        # Arbitrary binary in open_path -> 400
        r = client.post(
            "/api/wsl/win-op",
            json={"op": "open_path", "path": r"C:\Windows\System32\calc.exe"},
            headers=headers,
        )
        assert r.status_code == 400

        # Companion UI URL in open_path -> 200
        r = client.post(
            "/api/wsl/win-op",
            json={"op": "open_path", "path": "http://127.0.0.1:18765"},
            headers=headers,
        )
        assert r.status_code == 200

        # File under MEDIA_DIR in open_path -> 200
        r = client.post(
            "/api/wsl/win-op",
            json={"op": "open_path", "path": media_win_root + r"\shot.png"},
            headers=headers,
        )
        assert r.status_code == 200

    assert len(forwarded) == 4


def test_launch_browser_pins_user_data_dir_against_alternate_spellings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Omitting the flag, or using another spelling, must not open a second account."""
    profiles_root = r"C:\Users\Alice\AppData\Local\gemini-web-bridge-cli\profiles\proj123"
    allowed = profiles_root + r"\default"
    monkeypatch.setattr(wsl_proc, "is_wsl", lambda: True)
    monkeypatch.setattr(wsl_proc, "resolve_wsl_windows_profiles_root", lambda _root, _cfg="": profiles_root)
    monkeypatch.setattr(wsl_proc, "find_wsl_windows_browser_pids", lambda **_k: [])
    monkeypatch.setattr(
        wsl_proc,
        "resolve_wsl_windows_profile_dir",
        lambda _root, pid, _cfg="": profiles_root + "\\" + pid,
    )
    monkeypatch.setattr(
        srv.state,
        "config",
        {**srv.state.config, "profiles": {"active": "default", "items": {"default": {}}}},
    )
    forwarded: list[dict] = []
    monkeypatch.setattr(
        wsl_proc.get_win_worker(),
        "request",
        lambda payload: forwarded.append(payload) or {"ok": True},
    )
    headers = {"x-goog-api-key": srv.state.token}
    exe = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
    with TestClient(srv.app) as client:
        omitted = client.post(
            "/api/wsl/win-op",
            json={"op": "launch_browser", "exe": exe, "profile_dir": allowed, "args": ["--no-first-run"]},
            headers=headers,
        )
        spaced = client.post(
            "/api/wsl/win-op",
            json={
                "op": "launch_browser",
                "exe": exe,
                "profile_dir": allowed,
                "args": ["--user-data-dir", r"C:\Users\Alice\evil"],
            },
            headers=headers,
        )
        slashed = client.post(
            "/api/wsl/win-op",
            json={
                "op": "launch_browser",
                "exe": exe,
                "profile_dir": allowed,
                "args": [r"/user-data-dir=C:\Users\Alice\evil"],
            },
            headers=headers,
        )
        dashed = client.post(
            "/api/wsl/win-op",
            json={
                "op": "launch_browser",
                "exe": exe,
                "profile_dir": allowed,
                "args": [r"-user-data-dir=C:\Users\Alice\evil"],
            },
            headers=headers,
        )
        omitted_args = client.post(
            "/api/wsl/win-op",
            json={"op": "launch_browser", "exe": exe, "profile_dir": allowed},
            headers=headers,
        )
        end_of_options = client.post(
            "/api/wsl/win-op",
            json={"op": "launch_browser", "exe": exe, "profile_dir": allowed, "args": ["--", "positional"]},
            headers=headers,
        )
    assert omitted.status_code == 200, omitted.text
    assert forwarded[0]["args"][-1] == f"--user-data-dir={allowed}"
    assert all("evil" not in arg.lower() for arg in forwarded[0]["args"])
    assert omitted_args.status_code == 200, omitted_args.text
    assert forwarded[1]["args"] == [f"--user-data-dir={allowed}"]
    assert end_of_options.status_code == 200, end_of_options.text
    pinned = forwarded[2]["args"]
    assert pinned.index(f"--user-data-dir={allowed}") < pinned.index("--")
    assert spaced.status_code == 400
    assert slashed.status_code == 400
    assert dashed.status_code == 400
    assert len(forwarded) == 3


def test_launch_browser_refuses_when_another_account_is_running_or_the_probe_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profiles_root = r"C:\Users\Alice\AppData\Local\gemini-web-bridge-cli\profiles\proj123"
    allowed = profiles_root + r"\default"
    monkeypatch.setattr(wsl_proc, "is_wsl", lambda: True)
    monkeypatch.setattr(wsl_proc, "resolve_wsl_windows_profiles_root", lambda _root, _cfg="": profiles_root)
    monkeypatch.setattr(
        wsl_proc,
        "resolve_wsl_windows_profile_dir",
        lambda _root, pid, _cfg="": profiles_root + "\\" + pid,
    )
    monkeypatch.setattr(
        srv.state,
        "config",
        {**srv.state.config, "profiles": {"active": "default", "items": {"default": {}}}},
    )
    forwarded: list[dict] = []
    monkeypatch.setattr(
        wsl_proc.get_win_worker(),
        "request",
        lambda payload: forwarded.append(payload) or {"ok": True},
    )
    answers = {
        "root": [4242],
        "own": [],
        "companion": [],
    }

    def _pids(*, profile_dir=None, profiles_root=None):
        if profiles_root:
            return answers["root"]
        if profile_dir and profile_dir.endswith("\\_companion"):
            return answers["companion"]
        if profile_dir:
            return answers["own"]
        return None

    monkeypatch.setattr(wsl_proc, "find_wsl_windows_browser_pids", _pids)
    headers = {"x-goog-api-key": srv.state.token}
    exe = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
    with TestClient(srv.app) as client:
        busy = client.post(
            "/api/wsl/win-op",
            json={"op": "launch_browser", "exe": exe, "profile_dir": allowed, "args": ["--no-first-run"]},
            headers=headers,
        )
        answers["root"] = None
        unknown = client.post(
            "/api/wsl/win-op",
            json={"op": "launch_browser", "exe": exe, "profile_dir": allowed, "args": ["--no-first-run"]},
            headers=headers,
        )
    assert busy.status_code == 409, busy.text
    assert unknown.status_code == 503, unknown.text
    assert forwarded == []


# ---------------------------------------------------------------------------
# 2. Empty POST body (Content-Length: 0) & api_new_chat failure preservation
# ---------------------------------------------------------------------------


def test_empty_post_content_length_zero_and_failed_api_new_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    ext = SimpleNamespace(
        client_id="ext_1",
        profile_id="default",
        editor_ready=True,
        url="https://gemini.google.com/app",
        last_seen=1,
        active_model="Pro",
        thinking_level="Medium",
        chat_mode="Chat",
        available_models=[],
        available_thinking_levels=[],
        aa_stats={},
        version="1.3.14-bridge",
        tab_id=1,
    )
    monkeypatch.setattr(srv.state, "config", {**srv.state.config, "profiles": {"active": "default", "items": {"default": {}}}})
    monkeypatch.setattr(srv.state, "extensions", {"default": ext})
    monkeypatch.setattr(srv.state, "turn_lock", asyncio.Lock())
    monkeypatch.setattr(srv.state, "broadcast_companion", AsyncMock())
    monkeypatch.setattr(
        srv.state,
        "send_ext_request",
        AsyncMock(return_value={"ok": False, "error": "New chat button missing"}),
    )

    srv.state.session = srv.SessionMetrics()
    srv.state.session.turn_count = 7
    srv.state.session.pending_handoff_brief = "keep this brief"

    with TestClient(srv.app) as client:
        # Content-Length: 0 must not raise 500 JSONDecodeError
        r_think = client.post("/api/thinking/switch", content=b"", headers={"content-length": "0"})
        assert r_think.status_code == 200

        r_dom = client.post("/api/debug/dom", content=b"", headers={"content-length": "0"})
        assert r_dom.status_code == 200

        r_dl = client.post("/api/files/download", content=b"", headers={"content-length": "0"})
        assert r_dl.status_code == 200

        # Failed /api/session/new must preserve session counters & pending_handoff_brief
        r_new = client.post("/api/session/new")
        assert r_new.status_code == 200
        assert r_new.json()["ok"] is False
        assert srv.state.session.turn_count == 7
        assert srv.state.session.pending_handoff_brief == "keep this brief"


# ---------------------------------------------------------------------------
# 3. WSLWinWorker timeout recovery (no permanent deadlock)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX select timeout test")
def test_wsl_win_worker_recovers_from_hanging_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mock_ps = tmp_path / "hang_ps.py"
    mock_ps.write_text(
        "import json, sys, time\n"
        "print(json.dumps({'ready': True}), flush=True)\n"
        "for line in sys.stdin:\n"
        "    req = json.loads(line)\n"
        "    op = req.get('op')\n"
        "    if op == 'quit': break\n"
        "    if op == 'hang':\n"
        "        time.sleep(30)\n"
        "    elif op == 'partial_hang':\n"
        "        sys.stdout.write('{\"ok\":')\n"
        "        sys.stdout.flush()\n"
        "        time.sleep(30)\n"
        "    else:\n"
        "        print(json.dumps({'ok': True, 'op': op}), flush=True)\n",
        encoding="utf-8",
    )

    worker = wsl_proc.WSLWinWorker()
    monkeypatch.setattr(wsl_proc, "find_powershell_exe", lambda: str(mock_ps))

    real_popen = subprocess.Popen

    def fake_popen(cmd, **kw):
        return real_popen([sys.executable, str(mock_ps)], **{k: v for k, v in kw.items() if k != "cwd"})

    monkeypatch.setattr(wsl_proc.subprocess, "Popen", fake_popen)

    try:
        # Hanging op must time out promptly instead of deadlocking forever
        resp = worker.request({"op": "hang"}, timeout_s=0.25)
        assert resp is None
        # Partial line without newline must also time out instead of blocking in readline
        resp_partial = worker.request({"op": "partial_hang"}, timeout_s=0.25)
        assert resp_partial is None
        # Subsequent normal op must respawn and succeed
        resp2 = worker.request({"op": "ping"}, timeout_s=2.0)
        assert resp2 == {"ok": True, "op": "ping"}
    finally:
        worker.shutdown()


# ---------------------------------------------------------------------------
# 4. sync_wsl_extension_mirror retries failed file copies
# ---------------------------------------------------------------------------


def test_sync_wsl_extension_mirror_retries_failed_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GWB_WSL_WIN_LOCALAPPDATA", r"C:\Users\Alice\AppData\Local")
    wsl_proc.clear_path_caches()

    repo = tmp_path / "repo"
    ext_dir = repo / "extension"
    ext_dir.mkdir(parents=True)
    (ext_dir / "manifest.json").write_text('{"version":"1.0"}', encoding="utf-8")
    (ext_dir / "worker.js").write_text("console.log('v1');", encoding="utf-8")

    monkeypatch.setattr(
        wsl_proc,
        "wsl_to_windows_path",
        lambda p: r"\\wsl.localhost\Ubuntu" + str(Path(p).resolve()).replace("/", "\\"),
    )
    fake_ntfs = tmp_path / "fake_ntfs"
    monkeypatch.setattr(
        wsl_proc,
        "windows_to_wsl_path",
        lambda w: str(fake_ntfs / w[3:].replace("\\", "/")) if w.startswith("C:\\") else None,
    )

    real_copy2 = wsl_proc.shutil.copy2
    real_copyfile = wsl_proc.shutil.copyfile
    fail_once = {"worker.js": True}

    def flaky_copy2(src, dst, **kw):
        if Path(src).name == "worker.js" and fail_once["worker.js"]:
            raise OSError("transient lock")
        return real_copy2(src, dst, **kw)

    def flaky_copyfile(src, dst, **kw):
        if Path(src).name == "worker.js" and fail_once["worker.js"]:
            raise OSError("transient lock")
        return real_copyfile(src, dst, **kw)

    monkeypatch.setattr(wsl_proc.shutil, "copy2", flaky_copy2)
    monkeypatch.setattr(wsl_proc.shutil, "copyfile", flaky_copyfile)

    wsl_proc.sync_wsl_extension_mirror(repo)
    slug = wsl_proc.project_slug(repo)
    mirror = fake_ntfs / "Users" / "Alice" / "AppData" / "Local" / "gemini-web-bridge-cli" / "extension" / slug
    assert (mirror / "manifest.json").is_file()
    assert not (mirror / "worker.js").exists()

    # Second sync must retry worker.js because it was excluded from persisted manifest
    fail_once["worker.js"] = False
    wsl_proc.sync_wsl_extension_mirror(repo)
    assert (mirror / "worker.js").read_text(encoding="utf-8") == "console.log('v1');"


# ---------------------------------------------------------------------------
# 5. secrets.json permissions, app.js showToast & bridge-ws.js image guard
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file permission test")
def test_load_or_create_token_restricts_secrets_permissions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sec_path = tmp_path / "secrets.json"
    monkeypatch.setattr(srv, "SECRETS_PATH", sec_path)
    tok = srv.load_or_create_token()
    assert tok.startswith("gwb_")
    mode = stat.S_IMODE(sec_path.stat().st_mode)
    assert mode == 0o600


def test_app_js_uses_show_toast_and_bridge_ws_guards_image_fetch() -> None:
    repo_root = Path(__file__).resolve().parent.parent

    app_js = (repo_root / "bridge" / "static" / "app.js").read_text(encoding="utf-8")
    # Ensure no bare `toast(` calls remain (function is `showToast`)
    assert re.search(r"(?<![A-Za-z0-9_])toast\s*\(", app_js) is None
    assert "showToast(" in app_js

    ws_js = (repo_root / "extension" / "src" / "background" / "bridge-ws.js").read_text(encoding="utf-8")
    m_helper = re.search(r"async function fetchAllowedMediaBuffer\(url, kindLabel\)\s*\{[\s\S]*?\n  \}", ws_js)
    assert m_helper is not None
    helper_body = m_helper.group(0)
    assert "isAllowedGeneratedFileUrl(url)" in helper_body
    assert "MAX_GENERATED_FILE_BYTES" in helper_body

    m_img = re.search(r"async function fetchImageAsBase64\(url\)\s*\{[\s\S]*?\n  \}", ws_js)
    assert m_img is not None
    assert "fetchAllowedMediaBuffer(url" in m_img.group(0)

    # Reject unsafe blob: origins while allowing Gemini blob: and Google HTTPS origins
    m_allow = re.search(r"function isAllowedGeneratedFileUrl\(rawUrl\)\s*\{[\s\S]*?\n  \}", ws_js)
    assert m_allow is not None
    res_node = subprocess.run(
        [
            "node",
            "-e",
            f"{m_allow.group(0)}\n"
            "const a = require('assert');\n"
            "a.strictEqual(isAllowedGeneratedFileUrl('https://lh3.googleusercontent.com/abc'), true);\n"
            "a.strictEqual(isAllowedGeneratedFileUrl('blob:https://gemini.google.com/uuid'), true);\n"
            "a.strictEqual(isAllowedGeneratedFileUrl('blob:http://127.0.0.1:8080/uuid'), false);\n"
            "a.strictEqual(isAllowedGeneratedFileUrl('blob:https://evil.com/uuid'), false);\n",
        ],
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert res_node.returncode == 0, res_node.stderr


# ---------------------------------------------------------------------------
# 6. Modular audit regressions (media XSS, CANCEL_TURN, stop isolation, slot files, Go callback)
# ---------------------------------------------------------------------------


def test_serve_media_sandboxes_non_image_files_and_honors_strict_auth(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = srv.MediaStore(tmp_path)
    html_rec = store.save_downloaded_file(
        b"<script>fetch('/api/config',{method:'POST'})</script>",
        filename="report.html",
        mime_type="text/html",
    )
    svg_rec = store.save_downloaded_file(
        b"<svg xmlns='http://www.w3.org/2000/svg' onload='alert(1)'/>",
        filename="diagram.svg",
        mime_type="image/svg+xml",
    )
    png_rec = store.save_downloaded_file(
        b"\x89PNG\r\n\x1a\n" + b"0" * 16,
        filename="shot.png",
        mime_type="image/png",
    )
    monkeypatch.setattr(srv.state, "media_store", store)
    monkeypatch.setattr(srv.state, "config", {**srv.state.config, "host": "127.0.0.1", "strict_local_api_auth": False})

    with TestClient(srv.app) as client:
        # Non-image active content must be forced to attachment + sandbox + nosniff
        for rec in (html_rec, svg_rec):
            r = client.get(f"/media/{rec['filename']}")
            assert r.status_code == 200
            assert r.headers.get("x-content-type-options") == "nosniff"
            assert r.headers.get("content-security-policy") == "sandbox"
            disp = r.headers.get("content-disposition") or ""
            assert "attachment;" in disp
            assert f"filename*=UTF-8''{rec['filename']}" in disp
            assert "{utf8_name}" not in disp
            assert r.headers.get("content-type", "").startswith("application/octet-stream")

        # Safe raster images remain inline for Companion UI gallery previews
        r_png = client.get(f"/media/{png_rec['filename']}")
        assert r_png.status_code == 200
        assert r_png.headers.get("x-content-type-options") == "nosniff"
        assert "attachment" not in (r_png.headers.get("content-disposition") or "")

        # Strict local auth mode requires credentials on /media/{filename}
        monkeypatch.setattr(srv.state, "config", {**srv.state.config, "host": "127.0.0.1", "strict_local_api_auth": True})
        r_unauth = client.get(f"/media/{png_rec['filename']}")
        assert r_unauth.status_code == 401
        r_auth = client.get(f"/media/{png_rec['filename']}", headers={"x-goog-api-key": srv.state.token})
        assert r_auth.status_code == 200


def test_api_stop_turn_isolates_primary_slot_from_secondary_sessions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ext = SimpleNamespace(
        client_id="ext_1",
        profile_id="default",
        editor_ready=True,
        url="https://gemini.google.com/app",
        last_seen=1,
        active_model="Pro",
        thinking_level="Medium",
        chat_mode="Task",
        available_models=[],
        available_thinking_levels=[],
        aa_stats={},
        version="1.4.0-bridge",
        tab_id=10,
    )
    pool = srv.SlotPool(
        primary_lock=asyncio.Lock(),
        primary_session=srv.SessionMetrics(),
        session_factory=srv.SessionMetrics,
        max_slots=3,
    )
    res_w1 = pool.reserve("worker1")
    assert res_w1.slot is not None
    res_w1.slot.tab_id = 202
    res_w1.slot.window_id = 303

    q0: asyncio.Queue = asyncio.Queue()
    q1: asyncio.Queue = asyncio.Queue()
    pool.primary.active_turn = {"turn_id": "turn_primary"}
    res_w1.slot.active_turn = {"turn_id": "turn_worker1"}

    monkeypatch.setattr(srv.state, "slot_pool", pool)
    monkeypatch.setattr(srv.state, "active_turn_queues", {"turn_primary": q0, "turn_worker1": q1})
    monkeypatch.setattr(srv.state, "extensions", {"ext_1": ext})
    monkeypatch.setattr(srv.state, "config", {**srv.state.config, "profiles": {"active": "default", "items": {"default": {}}}})
    sent_reqs: list[dict] = []

    async def _fake_send_ext(_ext, payload, timeout_s=5.0):
        sent_reqs.append(payload)
        return {"ok": True, "clickedStop": True}

    monkeypatch.setattr(srv.state, "send_ext_request", _fake_send_ext)

    with TestClient(srv.app) as client:
        # Unscoped /api/turn/stop must ONLY stop slot_0, leaving worker1 untouched
        r = client.post("/api/turn/stop")
        assert r.status_code == 200
        assert r.json()["slot_id"] == "slot_0"
        assert not q0.empty()
        assert q1.empty()
        assert sent_reqs[-1] == {"type": "STOP_TURN"}

        # Scoped X-Bridge-Session: worker1 stops worker1 with its tabId/slotId
        r2 = client.post("/api/turn/stop", headers={"X-Bridge-Session": "worker1"})
        assert r2.status_code == 200
        assert r2.json()["slot_id"] == res_w1.slot.slot_id
        assert not q1.empty()
        assert sent_reqs[-1]["tabId"] == 202
        assert sent_reqs[-1]["slotId"] == res_w1.slot.slot_id


def test_execute_web_turn_sends_cancel_turn_on_caller_disconnect() -> None:
    async def _run() -> list[dict]:
        sent: list[dict] = []

        class _FakeWS:
            async def send_text(self, text: str) -> None:
                sent.append(json.loads(text))

        ext = SimpleNamespace(
            client_id="ext_cancel_test",
            profile_id="default",
            ws=_FakeWS(),
            url="https://gemini.google.com/app",
            active_model="Pro",
        )
        pool = srv.SlotPool(
            primary_lock=asyncio.Lock(),
            primary_session=srv.SessionMetrics(),
            session_factory=srv.SessionMetrics,
            max_slots=3,
        )
        res = pool.reserve("sub_cancel")
        assert res.slot is not None
        res.slot.tab_id = 404

        orig_exts = srv.state.extensions
        orig_pool = srv.state.slot_pool
        srv.state.extensions = {"ext_cancel_test": ext}
        srv.state.slot_pool = pool
        try:
            agen = srv.execute_web_turn(
                ext,
                "hello",
                [],
                apply_prefix=False,
                slot=res.slot,
                turn_timeout_s=60.0,
            )
            task = asyncio.create_task(agen.__anext__())
            await asyncio.sleep(0.05)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await agen.aclose()
            await asyncio.sleep(0.05)
        finally:
            srv.state.extensions = orig_exts
            srv.state.slot_pool = orig_pool
        return sent

    msgs = asyncio.run(_run())
    types = [m.get("type") for m in msgs]
    assert "SEND_PROMPT" in types
    assert "CANCEL_TURN" in types
    cancel_msg = next(m for m in msgs if m.get("type") == "CANCEL_TURN")
    assert cancel_msg.get("tabId") == 404
    assert cancel_msg.get("slotId") == "slot_1"


def test_remote_files_endpoints_forward_secondary_slot_tab_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ext = SimpleNamespace(
        client_id="ext_files",
        profile_id="default",
        editor_ready=True,
        url="https://gemini.google.com/app",
        last_seen=1,
        active_model="Pro",
        thinking_level="Medium",
        chat_mode="Task",
        available_models=[],
        available_thinking_levels=[],
        aa_stats={},
        version="1.4.0-bridge",
        tab_id=10,
    )
    pool = srv.SlotPool(
        primary_lock=asyncio.Lock(),
        primary_session=srv.SessionMetrics(),
        session_factory=srv.SessionMetrics,
        max_slots=3,
    )
    res = pool.reserve("dl_worker")
    assert res.slot is not None
    res.slot.tab_id = 505

    sent_reqs: list[dict] = []

    async def _fake_send_ext(_ext, payload, timeout_s=20.0):
        sent_reqs.append(payload)
        return {"ok": True, "files": [], "errors": []}

    monkeypatch.setattr(srv.state, "slot_pool", pool)
    monkeypatch.setattr(srv.state, "extensions", {"ext_files": ext})
    monkeypatch.setattr(srv.state, "config", {**srv.state.config, "profiles": {"active": "default", "items": {"default": {}}}})
    monkeypatch.setattr(srv.state, "send_ext_request", _fake_send_ext)

    with TestClient(srv.app) as client:
        r_list = client.get("/api/files/remote", headers={"X-Bridge-Session": "dl_worker"})
        assert r_list.status_code == 200
        assert sent_reqs[-1]["type"] == "LIST_GENERATED_FILES"
        assert sent_reqs[-1]["tabId"] == 505
        assert sent_reqs[-1]["slotId"] == res.slot.slot_id

        r_dl = client.post("/api/files/download", json={"target": "latest"}, headers={"X-Bridge-Session": "dl_worker"})
        assert r_dl.status_code == 200
        assert sent_reqs[-1]["type"] == "DOWNLOAD_GENERATED_FILES"
        assert sent_reqs[-1]["tabId"] == 505
        assert sent_reqs[-1]["slotId"] == res.slot.slot_id

        r_chat_list = client.post(
            "/v1beta/models/gemini-web:generateContent",
            headers={"x-goog-api-key": srv.state.token, "X-Bridge-Session": "dl_worker"},
            json={"contents": [{"role": "user", "parts": [{"text": "/download list"}]}]},
        )
        assert r_chat_list.status_code == 200
        assert sent_reqs[-1]["type"] == "LIST_GENERATED_FILES"
        assert sent_reqs[-1]["tabId"] == 505
        assert sent_reqs[-1]["slotId"] == res.slot.slot_id


def test_bridge_ws_handles_cancel_turn_and_go_helper_avoids_per_call_callback() -> None:
    repo_root = Path(__file__).resolve().parent.parent

    ws_js = (repo_root / "extension" / "src" / "background" / "bridge-ws.js").read_text(encoding="utf-8")
    assert "type === 'STOP_TURN' || type === 'CANCEL_TURN'" in ws_js

    go_src = (repo_root / "win-helper" / "main.go").read_text(encoding="utf-8")
    # syscall.NewCallback must be registered once at package level, never inside findWindowsForPIDs
    assert go_src.count("syscall.NewCallback(") == 1
    m_fn = re.search(r"func findWindowsForPIDs\b[\s\S]*?\n\}", go_src)
    assert m_fn is not None
    assert "NewCallback" not in m_fn.group(0)
    assert "cmdUS.Length < 2" in go_src

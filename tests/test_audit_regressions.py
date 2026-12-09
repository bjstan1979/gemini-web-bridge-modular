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

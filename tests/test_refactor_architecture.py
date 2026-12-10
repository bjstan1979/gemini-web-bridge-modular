"""Tests for the 5-pillar architecture refactor:
1. Network observation + Turn FSM (tested alongside Node test_turn_fsm.cjs)
2. Core/Routes modularization
3. Binary HTTP media streaming data-plane + unified auth (cookie + token + CORS guard)
4. Native Go Windows helper integration for WSL (no CDP) with PowerShell fallback
5. Headless zero-TUI SDK (bridge/sdk.py)
"""

from __future__ import annotations

import ast
import asyncio
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from bridge import server as srv
from bridge import wsl_proc
from bridge.core import auth as core_auth
from bridge.core import formatting as core_fmt
from bridge.core import models as core_models
from bridge.sdk import EXIT_AUTH_OR_CONFIG, BridgeError, GeminiBridgeClient


def test_core_modules_and_backward_compat_exports() -> None:
    assert srv.ExtensionConnection is core_models.ExtensionConnection
    assert srv.SessionMetrics is core_models.SessionMetrics
    assert srv._extract_conv_id is core_models._extract_conv_id
    assert srv._format_bytes is core_fmt._format_bytes
    assert srv._close_unbalanced_fences is core_fmt._close_unbalanced_fences
    assert srv.verify_bridge_auth is core_auth.verify_bridge_auth


def test_media_stream_upload_download_and_auth(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from bridge.media_store import MediaStore

    store = MediaStore(tmp_path / "media")
    monkeypatch.setattr(srv.state, "media_store", store)
    token = srv.state.token
    headers = {"x-goog-api-key": token}

    with TestClient(srv.app) as client:
        # 1. Unauthenticated stream upload -> 401
        r_unauth = client.post(
            "/api/media/stream?filename=hello.txt",
            content=b"secret bytes",
            headers={"Content-Type": "text/plain"},
        )
        assert r_unauth.status_code == 401

        # 2. Authenticated raw binary upload -> 200 + saved record
        payload = b"binary-payload-\x00\x01\x02-gemini-bridge"
        r_up = client.post(
            "/api/media/stream?filename=report.bin&source=generated",
            content=payload,
            headers={**headers, "Content-Type": "application/octet-stream"},
        )
        assert r_up.status_code == 200
        body = r_up.json()
        assert body["ok"] is True
        rec = body["record"]
        assert rec["size_bytes"] == len(payload)
        stream_url = body["stream_url"]
        assert stream_url.startswith("/api/media/stream/")

        # 3. Stream download back -> exact bytes
        r_dl = client.get(stream_url, headers=headers)
        assert r_dl.status_code == 200
        assert r_dl.content == payload

        # 4. Oversized Content-Length -> 413
        r_big = client.post(
            "/api/media/stream?filename=huge.bin",
            content=b"x",
            headers={**headers, "Content-Length": str(60 * 1024 * 1024)},
        )
        assert r_big.status_code == 413


def test_save_extension_files_accepts_already_saved_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from bridge.media_store import MediaStore

    store = MediaStore(tmp_path / "media")
    monkeypatch.setattr(srv.state, "media_store", store)
    rec = store.save_downloaded_file(
        b"hello-from-stream",
        filename="demo.txt",
        mime_type="text/plain",
        source="generated",
    )

    saved = asyncio.run(
        srv._save_extension_files(
            [
                {
                    "filename": "demo.txt",
                    "mimeType": "text/plain",
                    "sizeBytes": 17,
                    "alreadySaved": True,
                    "mediaRecord": rec,
                }
            ]
        )
    )
    assert len(saved) == 1
    assert saved[0]["filename"] == rec["filename"]
    assert saved[0]["size_bytes"] == 17


def test_unified_auth_cookie_and_cross_origin_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    token = srv.state.token

    with TestClient(srv.app) as client:
        # 1. Cross-origin unauthenticated write to /api/* -> 403 even in default mode
        r_cors = client.post(
            "/api/turn/stop",
            headers={"Origin": "https://evil.example.com"},
        )
        assert r_cors.status_code == 403

        # 2. Strict mode rejects unauthenticated write to /api/* -> 401
        monkeypatch.setitem(srv.state.config, "strict_local_api_auth", True)
        r_strict_noauth = client.post("/api/turn/stop")
        assert r_strict_noauth.status_code == 401

        # 3. GET / in strict mode must NOT hand out the equivalent-of-API-key cookie
        r_root = client.get("/")
        assert r_root.status_code == 200
        assert core_auth.COMPANION_COOKIE_NAME not in r_root.headers.get("set-cookie", "")

        # 3b. The cookie is only issued on explicit token login
        r_login = client.post("/api/companion/session", headers={"x-goog-api-key": token})
        assert r_login.status_code == 200
        set_cookie = r_login.headers.get("set-cookie", "")
        assert core_auth.COMPANION_COOKIE_NAME in set_cookie
        assert "httponly" in set_cookie.lower()
        assert "samesite=strict" in set_cookie.lower()

        # 3c. Token-less login is rejected
        with TestClient(srv.app) as anon_client:
            r_login_bad = anon_client.post("/api/companion/session")
            assert r_login_bad.status_code == 401

        # 4. Subsequent write with that cookie succeeds in strict mode!
        r_strict_cookie = client.post("/api/turn/stop")
        assert r_strict_cookie.status_code == 200

        # 5. Token header also succeeds in strict mode (without cookies)
        with TestClient(srv.app) as fresh_client:
            r_strict_tok = fresh_client.post("/api/turn/stop", headers={"x-goog-api-key": token})
            assert r_strict_tok.status_code == 200


def test_native_go_win_helper_binary_and_worker_preference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Verify pre-built Windows PE executable is present in repo
    repo_root = Path(__file__).resolve().parent.parent
    exe_path = repo_root / "win-helper" / "bin" / "gwb-win-helper.exe"
    assert exe_path.is_file(), f"Missing native Windows helper binary: {exe_path}"
    header = exe_path.read_bytes()[:2]
    assert header == b"MZ", "gwb-win-helper.exe is not a valid Windows PE binary"

    # 2. Verify WSLWinWorker prefers native-go backend when helper is found (using real OS pipes for select)
    fake_helper = tmp_path / "gwb-win-helper.exe"
    fake_helper.write_bytes(b"MZ")

    class _FakeProc:
        def __init__(self, ready_line: str) -> None:
            r_in, w_in = os.pipe()
            r_out, w_out = os.pipe()
            os.close(r_in)
            os.write(w_out, (ready_line + "\n").encode("utf-8"))
            os.close(w_out)
            self.stdin = os.fdopen(w_in, "w", encoding="utf-8")
            self.stdout = os.fdopen(r_out, "r", encoding="utf-8")
            self.stderr = None
            self.returncode = None

        def poll(self) -> Any:
            return self.returncode

        def terminate(self) -> None:
            self.returncode = 0

        def kill(self) -> None:
            self.returncode = -9

        def wait(self, timeout: float = 1.0) -> int:
            self.returncode = 0
            return 0

    spawned_cmds: list[list[str]] = []

    def _fake_popen(cmd: list[str], **kwargs: Any) -> _FakeProc:
        spawned_cmds.append(cmd)
        return _FakeProc('{"ready":true,"backend":"native-go"}')

    monkeypatch.setattr(wsl_proc, "find_native_win_helper_exe", lambda: str(fake_helper))
    monkeypatch.setattr(subprocess, "Popen", _fake_popen)

    worker = wsl_proc.WSLWinWorker()
    assert worker._start_locked() is True
    assert worker.backend == "native-go"
    assert spawned_cmds == [[str(fake_helper)]]
    worker.shutdown()


def test_win_helper_profiles_root_scope_is_forwarded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: stop-browsers/visibility sent `profiles_root`, but the Go helper only decoded
    `profile_dir`, so the native backend could never find or close a browser started with a
    shared profiles root. Both scope keys must reach the wire and match the PowerShell fallback.
    """
    captured: list[dict[str, Any]] = []

    class _Recorder:
        def is_running(self) -> bool:
            return True

        def request(self, payload: dict[str, Any], timeout_s: float = 12.0) -> dict[str, Any]:
            captured.append(dict(payload))
            return {"ok": True, "pids": [1234]}

    monkeypatch.setattr(wsl_proc, "_GLOBAL_WIN_WORKER", _Recorder())

    root = r"C:\Users\Example\AppData\Local\gemini-web-bridge-cli\profiles\abc123"
    assert wsl_proc.find_wsl_windows_browser_pids(profiles_root=root) == [1234]
    assert captured[-1] == {"op": "find_browser_pids", "profile_dir": "", "profiles_root": root}

    assert wsl_proc.stop_wsl_windows_browsers(root) == [1234]
    assert captured[-1] == {"op": "stop_browsers", "profiles_root": root}

    # The helper must decode profiles_root and match on the parsed --user-data-dir value.
    go_src = (Path(__file__).resolve().parent.parent / "win-helper" / "main.go").read_text(encoding="utf-8")
    assert 'json:"profiles_root"' in go_src
    assert "extractUserDataDir" in go_src
    # Empty scope must never match: strings.Contains(x, "") is always true, which made the helper
    # report the user's own Chrome (launched from the taskbar, no --user-data-dir) as the bridge
    # browser, so start-engine skipped its own launch and stop-all could target the wrong window.
    assert 'if scope == "" && rootScope == "" {' in go_src
    assert 'strings.Contains(cmd, "--type=")' not in go_src or 'ToLower(cmd), "--type="' in go_src
    # Matching must be on the parsed dir with a separator boundary, not a raw substring.
    assert 'dir == lowerScope' in go_src
    assert 'strings.HasPrefix(dir, lowerScope+`\\`)' in go_src


def test_pytest_run_never_overwrites_user_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Guard against tests mutating a real config.json.

    The autouse fixture in conftest.py pins ``profiles.active`` to ``default`` so the mock
    extension matches. Without also neutralising ``save_config``, any test that hits
    ``/api/profiles/switch`` writes that pinned value over the user's actual account choice.

    This test is deliberately hermetic: it redirects CONFIG_PATH at a temp file so it can run
    on a fresh clone with no config.json, and asserts the conftest sanitiser keeps that file
    byte-identical even when save_config() is called.
    """
    import json

    fake_config = tmp_path / "config.json"
    fake_config.write_text(json.dumps({"profiles": {"active": "real-account"}}), encoding="utf-8")
    monkeypatch.setattr(srv, "CONFIG_PATH", fake_config)

    # The fixture pins the in-memory view used by the mock extension ...
    assert srv.state.active_profile_id() == "default"
    # ... but the persisted choice must stay whatever it was on disk.
    before = fake_config.read_bytes()
    srv.save_config(dict(srv.state.config))
    assert fake_config.read_bytes() == before, "save_config wrote the real config.json"
    assert json.loads(before)["profiles"]["active"] == "real-account"


def test_sdk_zero_tui_imports_and_client_operations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo_root = Path(__file__).resolve().parent.parent

    # 1. Verify bridge/sdk.py AST has zero TUI or server imports
    sdk_src = (repo_root / "bridge" / "sdk.py").read_text(encoding="utf-8")
    tree = ast.parse(sdk_src)
    imported_roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_roots.add(node.module.split(".")[0])
    assert not (imported_roots & {"rich", "prompt_toolkit", "fastapi", "uvicorn"})

    # Also verify runtime import does not load prompt_toolkit, bridge.cli, or fastapi
    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{repo_root}{os.pathsep}{existing_pp}" if existing_pp else str(repo_root)
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, bridge.sdk; "
                "bad = [m for m in ('prompt_toolkit', 'bridge.cli', 'fastapi') if m in sys.modules]; "
                "assert not bad, f'Heavy modules leaked into SDK: {bad}'; "
                "print('OK')"
            ),
        ],
        cwd=str(repo_root),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout.strip() == "OK"

    # 2. GeminiBridgeClient works against TestClient for health, state, and binary stream upload
    from bridge.media_store import MediaStore

    store = MediaStore(tmp_path / "sdk_media")
    monkeypatch.setattr(srv.state, "media_store", store)
    sample = tmp_path / "sample.txt"
    sample.write_text("hello sdk stream", encoding="utf-8")

    with TestClient(srv.app) as tc:
        sdk = GeminiBridgeClient(base_url="", token=srv.state.token, http_client=tc)
        h = sdk.health()
        assert h.get("ok") is True or h.get("status") == "ok"
        st = sdk.state()
        assert "config" in st
        up = sdk.upload_stream(sample, source="upload")
        assert up["ok"] is True
        assert up["record"]["size_bytes"] == len("hello sdk stream")

        # Bad token raises BridgeError with EXIT_AUTH_OR_CONFIG
        bad_sdk = GeminiBridgeClient(base_url="", token="wrong-token", http_client=tc)
        with pytest.raises(BridgeError) as ei:
            bad_sdk.upload_stream(sample)
        assert ei.value.exit_code == EXIT_AUTH_OR_CONFIG

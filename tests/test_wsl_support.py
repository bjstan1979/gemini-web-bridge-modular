"""Unit and integration tests for native WSL (WSL1/WSL2) support and high-speed optimizations."""

from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest
from fastapi.testclient import TestClient
from rich.console import Console

from bridge import cli as cli_mod
from bridge import server as srv
from bridge import wsl_launcher
from bridge import wsl_proc


@pytest.fixture(autouse=True)
def _reset_wsl_caches() -> None:
    wsl_proc.clear_path_caches()
    yield
    wsl_proc.clear_path_caches()


# ---------------------------------------------------------------------------
# 1. WSL environment detection
# ---------------------------------------------------------------------------


def test_is_wsl_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wsl_proc.sys, "platform", "linux")
    monkeypatch.delenv("WSL_DISTRO_NAME", raising=False)
    monkeypatch.delenv("WSL_INTEROP", raising=False)
    monkeypatch.setattr(wsl_proc, "_read_proc_version", lambda: "Linux version 6.6.0-generic (gcc)")
    assert wsl_proc.is_wsl() is False

    monkeypatch.setenv("WSL_DISTRO_NAME", "Ubuntu-24.04")
    assert wsl_proc.is_wsl() is True
    monkeypatch.delenv("WSL_DISTRO_NAME", raising=False)

    monkeypatch.setattr(
        wsl_proc,
        "_read_proc_version",
        lambda: "Linux version 5.15.153.1-microsoft-standard-WSL2 (root@host)",
    )
    assert wsl_proc.is_wsl() is True

    monkeypatch.setattr(wsl_proc.sys, "platform", "darwin")
    assert wsl_proc.is_wsl() is False
    monkeypatch.setattr(wsl_proc.sys, "platform", "win32")
    assert wsl_proc.is_wsl() is False


# ---------------------------------------------------------------------------
# 2. Cached bidirectional path conversion & NTFS staging for ext4 repos
# ---------------------------------------------------------------------------


def test_path_conversion_mnt_and_windows_drive_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wsl_proc.shutil, "which", lambda _name: None)

    assert wsl_proc.wsl_to_windows_path("/mnt/c/Users/Alice/pic.png") == r"C:\Users\Alice\pic.png"
    assert wsl_proc.wsl_to_windows_path("/mnt/d/My Folder/app.py") == r"D:\My Folder\app.py"
    assert wsl_proc.wsl_to_windows_path(r"D:\already\windows") == r"D:\already\windows"

    assert wsl_proc.windows_to_wsl_path(r"C:\Users\Alice\pic.png") == "/mnt/c/Users/Alice/pic.png"
    assert wsl_proc.windows_to_wsl_path(r"D:/Work/My Dir/test.txt") == "/mnt/d/Work/My Dir/test.txt"
    assert wsl_proc.windows_to_wsl_path("/home/alice/file.txt") is None

    # Repeat calls hit LRU cache
    info_before = wsl_proc._windows_to_wsl_cached.cache_info().hits
    assert wsl_proc.windows_to_wsl_path(r"C:\Users\Alice\pic.png") == "/mnt/c/Users/Alice/pic.png"
    assert wsl_proc._windows_to_wsl_cached.cache_info().hits == info_before + 1


def test_env_disk_cache_avoids_repeated_cmd_exe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GWB_WSL_WIN_LOCALAPPDATA", raising=False)
    monkeypatch.setenv("WSL_DISTRO_NAME", "Ubuntu-24.04")
    monkeypatch.setattr(wsl_proc, "find_cmd_exe", lambda: "/mnt/c/Windows/System32/cmd.exe")

    calls = 0

    def fake_run(cmd, **kwargs):
        nonlocal calls
        calls += 1
        return subprocess.CompletedProcess(cmd, 0, stdout="C:\\Users\\Alice\\AppData\\Local\n", stderr="")

    monkeypatch.setattr(wsl_proc.subprocess, "run", fake_run)

    # First call queries cmd.exe and writes logs/.wsl_env_cache.json
    assert wsl_proc.get_windows_local_appdata(tmp_path) == r"C:\Users\Alice\AppData\Local"
    assert calls == 1

    # Clear in-memory cache (simulating a brand new process) -> reads disk cache with ZERO cmd.exe forks!
    wsl_proc.clear_path_caches()
    assert wsl_proc.get_windows_local_appdata(tmp_path) == r"C:\Users\Alice\AppData\Local"
    assert calls == 1


def test_resolve_profiles_and_ext4_manifest_delta_sync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GWB_WSL_WIN_LOCALAPPDATA", r"C:\Users\Alice\AppData\Local")

    repo = tmp_path / "gemini-web-bridge-cli"
    ext_dir = repo / "extension"
    (ext_dir / "src").mkdir(parents=True)
    (ext_dir / "manifest.json").write_text('{"version":"1.0"}', encoding="utf-8")
    (ext_dir / "src" / "boot.js").write_text("console.log(1);", encoding="utf-8")

    monkeypatch.setattr(
        wsl_proc,
        "wsl_to_windows_path",
        lambda p: r"\\wsl.localhost\Ubuntu" + str(Path(p).resolve()).replace("/", "\\"),
    )

    fake_ntfs_root = tmp_path / "fake_mnt_c"
    monkeypatch.setattr(
        wsl_proc,
        "windows_to_wsl_path",
        lambda w: str(fake_ntfs_root / w[3:].replace("\\", "/")) if w.startswith("C:\\") else None,
    )

    slug = wsl_proc.project_slug(repo)
    win_profiles_root = wsl_proc.resolve_wsl_windows_profiles_root(repo)
    assert win_profiles_root == rf"C:\Users\Alice\AppData\Local\gemini-web-bridge-cli\profiles\{slug}"
    assert (
        wsl_proc.resolve_wsl_windows_profile_dir(repo, "work")
        == rf"C:\Users\Alice\AppData\Local\gemini-web-bridge-cli\profiles\{slug}\work"
    )

    # 1. Initial sync copies all files and writes ext4 manifest
    win_ext = wsl_proc.sync_wsl_extension_mirror(repo)
    assert win_ext == rf"C:\Users\Alice\AppData\Local\gemini-web-bridge-cli\extension\{slug}"
    mirror_wsl = fake_ntfs_root / "Users" / "Alice" / "AppData" / "Local" / "gemini-web-bridge-cli" / "extension" / slug
    assert (mirror_wsl / "manifest.json").read_text(encoding="utf-8") == '{"version":"1.0"}'
    assert (mirror_wsl / "src" / "boot.js").read_text(encoding="utf-8") == "console.log(1);"

    # 2. Unchanged second sync must perform ZERO copies!
    copied: List[str] = []
    real_copy2 = shutil.copy2

    def spy_copy2(src, dst, **kw):
        copied.append(Path(src).name)
        return real_copy2(src, dst, **kw)

    monkeypatch.setattr(wsl_proc.shutil, "copy2", spy_copy2)
    wsl_proc.sync_wsl_extension_mirror(repo)
    assert copied == []

    # 3. Single-file edit copies ONLY that 1 changed file (delta sync, zero 9P walk!)
    (ext_dir / "src" / "boot.js").write_text("console.log(2); // updated", encoding="utf-8")
    wsl_proc.sync_wsl_extension_mirror(repo)
    assert copied == ["boot.js"]
    assert (mirror_wsl / "src" / "boot.js").read_text(encoding="utf-8") == "console.log(2); // updated"

    # 4. Deleting a source file removes it from mirror via delta diff
    (ext_dir / "src" / "boot.js").unlink()
    wsl_proc.sync_wsl_extension_mirror(repo)
    assert not (mirror_wsl / "src" / "boot.js").exists()

    # Case B: Repo on /mnt/d/... (native Windows drive -> zero mirroring)
    monkeypatch.setattr(
        wsl_proc,
        "wsl_to_windows_path",
        lambda p: r"D:\dev\gwb\extension" if str(p).endswith("extension") else r"D:\dev\gwb\profiles",
    )
    assert wsl_proc.resolve_wsl_windows_profiles_root(repo) == r"D:\dev\gwb\profiles"
    win_ext_direct, wsl_mirror = wsl_proc.resolve_wsl_windows_extension_dir(repo)
    assert win_ext_direct == r"D:\dev\gwb\extension"
    assert wsl_mirror is None


# ---------------------------------------------------------------------------
# 3. Zero-fork /proc/net/tcp port discovery & strict bridge ownership
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux /proc/net/tcp test")
def test_zero_fork_proc_net_tcp_port_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    # Disable ss & lsof to prove /proc/net/tcp works with ZERO subprocess forks
    monkeypatch.setattr(wsl_proc.shutil, "which", lambda _name: None)

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    bound_port = sock.getsockname()[1]
    try:
        pids = wsl_proc.find_listening_pids_for_port(bound_port)
        assert os.getpid() in pids
    finally:
        sock.close()


def test_wsl_proc_bridge_identity_strict_ownership(tmp_path: Path) -> None:
    proj_a = tmp_path / "proj A"
    proj_b = tmp_path / "proj B"
    proj_a.mkdir()
    proj_b.mkdir()

    assert (
        wsl_proc.is_project_bridge_process(
            9999,
            proj_a,
            cmdline="/usr/bin/python3 -m http.server 18765",
            cwd=str(proj_a),
            env_map={},
        )
        is False
    )

    assert (
        wsl_proc.is_project_bridge_process(
            9998,
            proj_a,
            cmdline=f"{proj_b}/venv/bin/python -m bridge.server",
            cwd=str(proj_b),
            env_map={"GEMINI_BRIDGE_ROOT": str(proj_b)},
        )
        is False
    )

    assert (
        wsl_proc.is_project_bridge_process(
            9997,
            proj_a,
            cmdline=f"{proj_a}/venv/bin/python -m bridge.server",
            cwd="/tmp",
            env_map={},
        )
        is True
    )

    assert (
        wsl_proc.is_project_bridge_process(
            9996,
            proj_a,
            cmdline="/usr/bin/python3 -m bridge.server",
            cwd="/tmp",
            env_map={"GEMINI_BRIDGE_ROOT": str(proj_a.resolve())},
        )
        is True
    )


# ---------------------------------------------------------------------------
# 4. Persistent resident WSLWinWorker RPC & automatic crash recovery
# ---------------------------------------------------------------------------


def test_wsl_win_worker_persistent_rpc_and_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Lightweight Python mock replacing powershell.exe to verify real stdin/stdout JSON RPC pipe
    mock_ps = tmp_path / "mock_ps.py"
    mock_ps.write_text(
        "import json, sys\n"
        "print(json.dumps({'ready': True}), flush=True)\n"
        "for line in sys.stdin:\n"
        "    req = json.loads(line)\n"
        "    op = req.get('op')\n"
        "    if op == 'quit': break\n"
        "    if op == 'crash': sys.exit(1)\n"
        "    if op == 'visibility':\n"
        "        print(json.dumps({'ok': True, 'windows': 1, 'hidden': req.get('action') == 'hide', 'error': ''}), flush=True)\n"
        "    else:\n"
        "        print(json.dumps({'ok': True, 'echo': op}), flush=True)\n",
        encoding="utf-8",
    )

    worker = wsl_proc.WSLWinWorker()
    monkeypatch.setattr(wsl_proc, "find_powershell_exe", lambda: str(mock_ps))

    real_popen = subprocess.Popen

    def fake_popen(cmd, **kw):
        return real_popen([sys.executable, str(mock_ps)], **{k: v for k, v in kw.items() if k != "cwd"})

    monkeypatch.setattr(wsl_proc.subprocess, "Popen", fake_popen)

    try:
        r1 = worker.request({"op": "visibility", "profile_dir": r"C:\p\default", "action": "hide"})
        assert r1 == {"ok": True, "windows": 1, "hidden": True, "error": ""}
        pid1 = worker._proc.pid  # type: ignore[union-attr]

        # Second call reuses the EXACT same resident process (zero cold start!)
        r2 = worker.request({"op": "visibility", "profile_dir": r"C:\p\default", "action": "show"})
        assert r2 == {"ok": True, "windows": 1, "hidden": False, "error": ""}
        assert worker._proc.pid == pid1  # type: ignore[union-attr]

        # Simulate crash -> worker automatically respawns on next request
        worker._proc.terminate()  # type: ignore[union-attr]
        worker._proc.wait(timeout=3)  # type: ignore[union-attr]
        r3 = worker.request({"op": "ping"})
        assert r3 == {"ok": True, "echo": "ping"}
    finally:
        worker.shutdown()


# ---------------------------------------------------------------------------
# 5. bridge/server.py: open_local_path, /api/profiles/switch, /api/browser/visibility, /api/wsl/win-op
# ---------------------------------------------------------------------------


def test_open_local_path_wsl_prefers_powershell(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Opening a file must go through PowerShell, not `cmd.exe /c start`.

    `cmd.exe` re-parses its arguments, so a path containing &, ^, %, | or ! is a
    command-injection vector. The launcher now encodes a Start-Process call
    instead; cmd.exe is only a guarded fallback.
    """
    sample = tmp_path / "pic.png"
    sample.write_bytes(b"png")

    monkeypatch.setattr(srv.sys, "platform", "linux")
    monkeypatch.setattr(wsl_proc, "is_wsl", lambda: True)
    monkeypatch.setattr(wsl_proc, "wsl_to_windows_path", lambda _p: r"C:\Temp\pic.png")
    monkeypatch.setattr(wsl_proc, "find_cmd_exe", lambda: "/mnt/c/Windows/System32/cmd.exe")
    monkeypatch.setattr(
        wsl_proc, "find_powershell_exe", lambda: "/mnt/c/Windows/System32/powershell.exe", raising=False
    )

    calls: List[List[str]] = []
    monkeypatch.setattr(srv.subprocess, "Popen", lambda cmd, **kw: calls.append(cmd) or object())

    ok, err = srv.open_local_path(sample)
    assert ok is True
    assert err == ""
    assert len(calls) == 1
    launched = calls[0]
    assert launched[0].endswith("powershell.exe")
    assert "-EncodedCommand" in launched
    # The shell metacharacters must never reach an argv the shell re-parses.
    assert not any("/c" == part for part in launched)


def test_open_local_path_wsl_falls_back_to_cmd_for_safe_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without PowerShell, a benign path still opens via cmd.exe."""
    sample = tmp_path / "pic.png"
    sample.write_bytes(b"png")

    monkeypatch.setattr(srv.sys, "platform", "linux")
    monkeypatch.setattr(wsl_proc, "is_wsl", lambda: True)
    monkeypatch.setattr(wsl_proc, "wsl_to_windows_path", lambda _p: r"C:\Temp\pic.png")
    monkeypatch.setattr(wsl_proc, "find_cmd_exe", lambda: "/mnt/c/Windows/System32/cmd.exe")
    monkeypatch.setattr(wsl_proc, "find_powershell_exe", lambda: "", raising=False)

    calls: List[List[str]] = []
    monkeypatch.setattr(srv.subprocess, "Popen", lambda cmd, **kw: calls.append(cmd) or object())

    ok, err = srv.open_local_path(sample)
    assert ok is True
    assert err == ""
    assert calls == [["/mnt/c/Windows/System32/cmd.exe", "/c", "start", "", r"C:\Temp\pic.png"]]


def test_open_local_path_wsl_refuses_cmd_for_injection_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A metacharacter-laden path must never be handed to cmd.exe."""
    sample = tmp_path / "pic.png"
    sample.write_bytes(b"png")

    monkeypatch.setattr(srv.sys, "platform", "linux")
    monkeypatch.setattr(wsl_proc, "is_wsl", lambda: True)
    monkeypatch.setattr(
        wsl_proc, "wsl_to_windows_path", lambda _p: r"C:\Temp\a&calc.exe.png"
    )
    monkeypatch.setattr(wsl_proc, "find_cmd_exe", lambda: "/mnt/c/Windows/System32/cmd.exe")
    monkeypatch.setattr(wsl_proc, "find_powershell_exe", lambda: "", raising=False)

    calls: List[List[str]] = []
    monkeypatch.setattr(srv.subprocess, "Popen", lambda cmd, **kw: calls.append(cmd) or object())

    ok, _err = srv.open_local_path(sample)
    assert ok is True
    # It must still open *somehow* (xdg-open in WSL) but never via cmd.exe,
    # because cmd.exe would re-parse "&" as a command separator.
    assert not any(c and c[0].endswith("cmd.exe") for c in calls), (
        "cmd.exe must not be invoked with shell metacharacters in the path"
    )
    assert calls, "the file should still be opened by a safe fallback"


def test_api_profiles_switch_wsl_dispatches_shell_script(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_root = tmp_path / "repo"
    script = fake_root / "scripts" / "wsl" / "switch-profile.sh"
    script.parent.mkdir(parents=True)
    script.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")

    monkeypatch.setattr(srv, "PROJECT_ROOT", fake_root)
    monkeypatch.setattr(srv, "PROFILES_DIR", fake_root / "profiles")
    monkeypatch.setattr(srv, "CONFIG_PATH", fake_root / "config.json")
    monkeypatch.setattr(srv.sys, "platform", "linux")
    monkeypatch.setattr(wsl_proc, "is_wsl", lambda: True)

    orig_cfg = dict(srv.state.config)
    monkeypatch.setattr(
        srv.state,
        "config",
        {
            **orig_cfg,
            "profiles": {
                "root_dir": "",
                "active": "default",
                "items": {"default": {"label": "Main"}, "work": {"label": "Work"}},
            },
        },
    )

    run_calls: List[Dict[str, Any]] = []

    class _Done:
        returncode = 0
        stdout = ""
        stderr = ""

    monkeypatch.setattr(
        srv.subprocess,
        "run",
        lambda cmd, **kw: run_calls.append({"cmd": cmd, "kwargs": kw}) or _Done(),
    )

    with TestClient(srv.app) as client:
        resp = client.post("/api/profiles/switch", json={"id": "work", "launch": True})
        assert resp.status_code == 200
        assert resp.json()["ok"] is True
        assert resp.json()["launched"] is True

    assert len(run_calls) == 1
    assert run_calls[0]["cmd"] == ["bash", str(script), "--profile", "work", "--skip-config-write"]
    assert run_calls[0]["kwargs"].get("timeout") == 45


def test_api_browser_visibility_and_wsl_win_op(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(srv.sys, "platform", "linux")
    monkeypatch.setattr(wsl_proc, "is_wsl", lambda: True)
    monkeypatch.setattr(wsl_proc, "find_powershell_exe", lambda: "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe")
    monkeypatch.setattr(
        wsl_proc,
        "resolve_wsl_windows_profile_dir",
        lambda _root, profile_id, _cfg="": rf"C:\Users\Alice\AppData\Local\gemini-web-bridge-cli\profiles\abc123\{profile_id}",
    )
    monkeypatch.setattr(srv.state, "config", {**srv.state.config, "profiles": {"active": "default", "items": {"default": {}}}})

    captured_cmds: List[List[str]] = []

    def fake_run(cmd, **kwargs):
        captured_cmds.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="COUNT=1;HIDDEN=True\n", stderr="")

    monkeypatch.setattr(srv.subprocess, "run", fake_run)

    with TestClient(srv.app) as client:
        resp = client.post("/api/browser/visibility", json={"action": "hide"})
        assert resp.status_code == 200
        assert resp.json() == {"ok": True, "windows": 1, "hidden": True, "error": ""}

    assert len(captured_cmds) == 1
    assert captured_cmds[0][0] == "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
    decoded_ps = base64.b64decode(captured_cmds[0][-1]).decode("utf-16-le")
    assert r"C:\Users\Alice\AppData\Local\gemini-web-bridge-cli\profiles\abc123\default" in decoded_ps

    # Test /api/wsl/win-op requires bridge auth and proxies allowed ops
    monkeypatch.setattr(wsl_proc.get_win_worker(), "request", lambda payload: {"ok": True, "pids": [4242]})
    auth_headers = {"x-goog-api-key": srv.state.token}
    with TestClient(srv.app) as client:
        r_unauth = client.post("/api/wsl/win-op", json={"op": "find_browser_pids", "profile_dir": r"C:\p\default"})
        assert r_unauth.status_code == 401
        r_op = client.post("/api/wsl/win-op", json={"op": "find_browser_pids", "profile_dir": r"C:\p\default"}, headers=auth_headers)
        assert r_op.status_code == 200
        assert r_op.json() == {"ok": True, "pids": [4242]}
        r_bad = client.post("/api/wsl/win-op", json={"op": "rm_rf"}, headers=auth_headers)
        assert r_bad.status_code == 400

    # Missing powershell.exe returns graceful error
    monkeypatch.setattr(wsl_proc, "find_powershell_exe", lambda: None)
    with TestClient(srv.app) as client:
        resp2 = client.post("/api/browser/visibility", json={"action": "show"})
        assert resp2.status_code == 200
        body = resp2.json()
        assert body["ok"] is False
        assert "powershell.exe" in body["error"]


# ---------------------------------------------------------------------------
# 6. bridge/cli.py: WSL shutdown_all_processes & launch_companion_ui
# ---------------------------------------------------------------------------


def test_cli_shutdown_and_companion_on_wsl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stop_sh = tmp_path / "scripts" / "wsl" / "stop-all.sh"
    stop_sh.parent.mkdir(parents=True)
    stop_sh.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")

    monkeypatch.setattr(cli_mod, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(cli_mod, "_SHUTDOWN_DONE", False)
    monkeypatch.setattr(cli_mod.sys, "platform", "linux")
    monkeypatch.setattr(wsl_proc, "is_wsl", lambda: True)

    run_calls: List[List[str]] = []
    monkeypatch.setattr(cli_mod.subprocess, "run", lambda cmd, **kw: run_calls.append(cmd) or subprocess.CompletedProcess(cmd, 0))

    cli_mod.shutdown_all_processes()
    assert run_calls == [["bash", str(stop_sh)]]

    console = Console(record=True)
    monkeypatch.setattr(wsl_proc, "find_cmd_exe", lambda: "/mnt/c/Windows/System32/cmd.exe")
    popen_calls: List[List[str]] = []
    monkeypatch.setattr(cli_mod.subprocess, "Popen", lambda cmd, **kw: popen_calls.append(cmd) or object())

    cli_mod.launch_companion_ui(console, base_url="http://127.0.0.1:18765")
    assert popen_calls[-1] == ["/mnt/c/Windows/System32/cmd.exe", "/c", "start", "", "http://127.0.0.1:18765"]

    comp_sh = tmp_path / "scripts" / "wsl" / "open-companion.sh"
    comp_sh.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    cli_mod.launch_companion_ui(console, base_url="http://127.0.0.1:18765")
    assert popen_calls[-1] == ["bash", str(comp_sh)]


# ---------------------------------------------------------------------------
# 7. @img: and @file: Windows path auto-translation on WSL
# ---------------------------------------------------------------------------


def test_wsl_windows_path_translation_for_img_and_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from bridge.features.context_inject import expand_prompt_mentions
    from bridge.gemini_sse import parse_img_directives

    folder = tmp_path / "My Folder"
    folder.mkdir()
    img_path = folder / "shot.png"
    img_path.write_bytes(
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
    )
    txt_path = folder / "readme.txt"
    txt_path.write_text("wsl windows path ok\n", encoding="utf-8")

    monkeypatch.setattr(wsl_proc, "is_wsl", lambda: True)
    mapping = {
        r"C:\Users\Alice\My Folder\shot.png": str(img_path),
        r"C:\Users\Alice\shot.png": str(img_path),
        r"C:\Users\Alice\My Folder\readme.txt": str(txt_path),
        r"C:\Users\Alice\readme.txt": str(txt_path),
    }
    monkeypatch.setattr(wsl_proc, "windows_to_wsl_path", lambda raw: mapping.get(raw.strip()))

    cleaned, imgs, errs = parse_img_directives(r'Inspect @img:"C:\Users\Alice\My Folder\shot.png" please')
    assert not errs
    assert len(imgs) == 1
    assert imgs[0]["filename"] == "shot.png"
    assert cleaned == "Inspect please"

    cleaned2, imgs2, errs2 = parse_img_directives(r"Check @img:C:\Users\Alice\shot.png now")
    assert not errs2
    assert len(imgs2) == 1

    res1 = expand_prompt_mentions(r'Read @file:"C:\Users\Alice\My Folder\readme.txt" ok', cwd=tmp_path)
    assert not res1.warnings
    assert "wsl windows path ok" in res1.prompt

    res2 = expand_prompt_mentions(r"Read @file:C:\Users\Alice\readme.txt ok", cwd=tmp_path)
    assert not res2.warnings
    assert "wsl windows path ok" in res2.prompt


# ---------------------------------------------------------------------------
# 8. wsl_launcher bootstrap idempotency & real stop-bridge.sh safety
# ---------------------------------------------------------------------------


def test_wsl_launcher_bootstrap_preserves_mtime_when_unchanged(tmp_path: Path) -> None:
    wsl_launcher._ensure_bootstrap_js(tmp_path, "127.0.0.1", 18765, "default")
    bp = tmp_path / "extension" / "src" / "shared" / "bridge-bootstrap.js"
    assert bp.is_file()
    mtime1 = bp.stat().st_mtime_ns
    wsl_launcher._ensure_bootstrap_js(tmp_path, "127.0.0.1", 18765, "default")
    assert bp.stat().st_mtime_ns == mtime1


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX bash shell script test")
def test_wsl_stop_bridge_sh_preserves_unrelated_pid(tmp_path: Path) -> None:
    fake_root = tmp_path / "wsl bridge test"
    (fake_root / "scripts" / "wsl").mkdir(parents=True)
    (fake_root / "logs").mkdir(parents=True)
    (fake_root / "bridge").mkdir(parents=True)

    repo_root = Path(__file__).resolve().parent.parent
    shutil.copy(repo_root / "scripts" / "wsl" / "stop-bridge.sh", fake_root / "scripts" / "wsl" / "stop-bridge.sh")
    shutil.copy(repo_root / "bridge" / "wsl_proc.py", fake_root / "bridge" / "wsl_proc.py")
    shutil.copy(repo_root / "bridge" / "wsl_launcher.py", fake_root / "bridge" / "wsl_launcher.py")
    (fake_root / "bridge" / "__init__.py").write_text("", encoding="utf-8")

    (fake_root / "config.json").write_text(json.dumps({"host": "127.0.0.1", "port": 19877}), encoding="utf-8")

    unrelated_proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        pid_file = fake_root / "logs" / "bridge.pid"
        pid_file.write_text(f"{unrelated_proc.pid}\n", encoding="utf-8")

        res = subprocess.run(
            ["bash", str(fake_root / "scripts" / "wsl" / "stop-bridge.sh")],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert res.returncode == 0
        assert unrelated_proc.poll() is None
        assert not pid_file.exists()
        assert "does not belong to this project's bridge.server" in res.stderr
    finally:
        unrelated_proc.terminate()
        try:
            unrelated_proc.wait(timeout=3)
        except Exception:
            unrelated_proc.kill()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal/proc test")
def test_wsl_pid_zombie_detection_and_launch_all_sigint_deferral(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import signal
    import threading
    import time

    # 1) _pid_is_alive should treat zombie/dead /proc/<pid>/stat state as not alive,
    # and _stop_pid_gracefully should reap direct child processes cleanly.
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    assert wsl_proc._pid_is_alive(child.pid) is True
    assert wsl_launcher._stop_pid_gracefully(child.pid) is True
    assert child.poll() is not None

    # 2) cmd_launch_all must defer SIGINT to the foreground CLI child without raising
    # KeyboardInterrupt or tearing down the session prematurely.
    fake_root = tmp_path / "launch_sigint_test"
    (fake_root / "config.json").parent.mkdir(parents=True, exist_ok=True)
    (fake_root / "config.json").write_text(
        json.dumps({"host": "127.0.0.1", "port": 19888, "gemini_mode": "chat"}),
        encoding="utf-8",
    )
    (fake_root / "logs").mkdir(exist_ok=True)

    monkeypatch.setattr(wsl_launcher, "_ensure_bootstrap_js", lambda *_a, **_kw: None)
    monkeypatch.setattr(wsl_launcher, "ensure_bridge_running", lambda *_a, **_kw: {"ok": True, "extension_connected": True})
    monkeypatch.setattr(wsl_launcher, "_http_json", lambda *_a, **_kw: {"ok": True})
    monkeypatch.setattr(wsl_launcher, "_resolve_venv_python", lambda _root: sys.executable)
    monkeypatch.setattr(wsl_proc, "resolve_wsl_windows_profile_dir", lambda *_a, **_kw: r"C:\fake\default")
    stop_calls: List[Path] = []
    monkeypatch.setattr(wsl_launcher, "cmd_stop_all", lambda r: stop_calls.append(r) or 0)
    sigint_sent = {"ok": False}

    def _send_sigint_soon() -> None:
        time.sleep(0.15)
        os.kill(os.getpid(), signal.SIGINT)
        sigint_sent["ok"] = True

    orig_popen = wsl_launcher.subprocess.Popen

    def fake_popen(cmd, **kw):
        return orig_popen(
            [sys.executable, "-c", "import time; time.sleep(0.35)"],
            cwd=kw.get("cwd"),
            env=kw.get("env"),
        )

    monkeypatch.setattr(wsl_launcher.subprocess, "Popen", fake_popen)
    t = threading.Thread(target=_send_sigint_soon, daemon=True)
    t.start()
    rc = wsl_launcher.cmd_launch_all(fake_root, no_companion=True)
    t.join(timeout=2)
    assert sigint_sent["ok"] is True
    assert rc == 0
    assert stop_calls == [fake_root]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal/proc test")
def test_launch_all_terminates_cli_child_on_sigterm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """If wsl_launcher receives SIGTERM, it must terminate its bridge.cli child instead of orphaning it."""
    import signal
    import threading
    import time

    fake_root = tmp_path / "launch_sigterm_test"
    fake_root.mkdir(parents=True, exist_ok=True)
    (fake_root / "config.json").write_text(
        json.dumps({"host": "127.0.0.1", "port": 19889, "gemini_mode": "chat"}),
        encoding="utf-8",
    )
    (fake_root / "logs").mkdir(exist_ok=True)

    monkeypatch.setattr(wsl_launcher, "_ensure_bootstrap_js", lambda *_a, **_kw: None)
    monkeypatch.setattr(wsl_launcher, "ensure_bridge_running", lambda *_a, **_kw: {"ok": True, "extension_connected": True})
    monkeypatch.setattr(wsl_launcher, "_http_json", lambda *_a, **_kw: {"ok": True})
    monkeypatch.setattr(wsl_launcher, "_resolve_venv_python", lambda _root: sys.executable)
    monkeypatch.setattr(wsl_proc, "resolve_wsl_windows_profile_dir", lambda *_a, **_kw: r"C:\fake\default")
    stop_calls: List[Path] = []
    monkeypatch.setattr(wsl_launcher, "cmd_stop_all", lambda r: stop_calls.append(r) or 0)

    spawned: List[subprocess.Popen] = []
    orig_popen = wsl_launcher.subprocess.Popen

    def fake_popen(cmd, **kw):
        p = orig_popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            cwd=kw.get("cwd"),
            env=kw.get("env"),
        )
        spawned.append(p)
        return p

    monkeypatch.setattr(wsl_launcher.subprocess, "Popen", fake_popen)

    def _send_sigterm_soon() -> None:
        time.sleep(0.15)
        os.kill(os.getpid(), signal.SIGTERM)

    t = threading.Thread(target=_send_sigterm_soon, daemon=True)
    t.start()
    try:
        with pytest.raises(SystemExit):
            wsl_launcher.cmd_launch_all(fake_root, no_companion=True)
    finally:
        t.join(timeout=2)
        for p in spawned:
            if p.poll() is None:
                p.kill()
                p.wait(timeout=2)

    assert len(spawned) == 1
    assert spawned[0].poll() is not None, "bridge.cli child must not be orphaned when launcher gets SIGTERM"
    assert stop_calls == [fake_root]


def test_validate_wsl_win_op_allows_focus_ops() -> None:
    assert srv._validate_wsl_win_op({"op": "get_foreground_hwnd"}, wsl_proc) == {
        "op": "get_foreground_hwnd"
    }
    assert srv._validate_wsl_win_op({"op": "restore_focus", "hwnd": 123456}, wsl_proc) == {
        "op": "restore_focus",
        "hwnd": 123456,
    }
    with pytest.raises(srv.HTTPException) as exc_info:
        srv._validate_wsl_win_op({"op": "restore_focus", "hwnd": 0}, wsl_proc)
    assert exc_info.value.status_code == 400


def test_cmd_launch_all_captures_and_restores_terminal_focus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Launching interactive CLI must save terminal HWND before Chrome starts and restore focus after hide."""
    from bridge import wsl_launcher

    fake_root = tmp_path / "launch_focus_test"
    fake_root.mkdir(parents=True, exist_ok=True)
    (fake_root / "config.json").write_text(
        json.dumps({"host": "127.0.0.1", "port": 19890, "gemini_mode": "chat"}),
        encoding="utf-8",
    )
    (fake_root / "logs").mkdir(exist_ok=True)

    timeline: List[str] = []

    monkeypatch.setattr(wsl_launcher, "_ensure_bootstrap_js", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        wsl_launcher,
        "ensure_bridge_running",
        lambda *_a, **_kw: {"ok": True, "extension_connected": False},
    )
    monkeypatch.setattr(wsl_launcher, "_resolve_venv_python", lambda _root: sys.executable)
    monkeypatch.setattr(wsl_proc, "resolve_wsl_windows_profile_dir", lambda *_a, **_kw: r"C:\fake\default")
    monkeypatch.setattr(wsl_launcher, "cmd_stop_all", lambda _r: 0)

    def fake_win_op(_host, _port, payload, **_kw):
        op = payload.get("op")
        if op == "get_foreground_hwnd":
            timeline.append("capture_fg")
            return {"ok": True, "hwnd": 987654}
        if op == "find_browser_pids":
            return {"ok": True, "pids": []}
        if op == "restore_focus":
            timeline.append(f"restore_fg:{payload.get('hwnd')}")
            return {"ok": True, "restored": True}
        return {"ok": True}

    def fake_start_engine(*_a, **_kw):
        timeline.append("start_chrome")
        return 0

    def fake_http(_host, _port, method, path, **_kw):
        if path == "/api/health":
            return {"ok": True, "extension_connected": True}
        if path == "/api/browser/visibility":
            timeline.append("hide_chrome")
            return {"ok": True}
        return {"ok": True}

    class FakeProc:
        def wait(self) -> int:
            timeline.append("cli_running")
            return 0

        def poll(self) -> int:
            return 0

    monkeypatch.setattr(wsl_launcher, "_win_op", fake_win_op)
    monkeypatch.setattr(wsl_launcher, "cmd_start_engine", fake_start_engine)
    monkeypatch.setattr(wsl_launcher, "_http_json", fake_http)
    monkeypatch.setattr(wsl_launcher.subprocess, "Popen", lambda *_a, **_kw: FakeProc())

    rc = wsl_launcher.cmd_launch_all(fake_root, no_companion=True)
    assert rc == 0
    assert timeline[0] == "capture_fg"
    assert timeline.index("capture_fg") < timeline.index("start_chrome")
    assert timeline.index("start_chrome") < timeline.index("hide_chrome")
    assert timeline.index("hide_chrome") < timeline.index("restore_fg:987654")
    assert timeline.index("restore_fg:987654") < timeline.index("cli_running")


def test_native_win_helper_smoke_focus_rpc() -> None:
    """Smoke-test the compiled windowsgui gwb-win-helper.exe JSON pipe & get_foreground_hwnd on WSL."""
    if not wsl_proc.is_wsl():
        pytest.skip("WSL only")
    exe = wsl_proc.find_native_win_helper_exe()
    if not exe:
        pytest.skip("gwb-win-helper.exe not present")
    worker = wsl_proc.WSLWinWorker()
    try:
        ping = worker.request({"op": "ping"}, timeout_s=5.0)
        assert ping is not None and ping.get("ok") is True
        assert worker.backend == "native-go"
        fg = worker.request({"op": "get_foreground_hwnd"}, timeout_s=5.0)
        assert fg is not None and fg.get("ok") is True
        assert isinstance(fg.get("hwnd"), int)
    finally:
        worker.shutdown()


def test_wsl_launcher_includes_disable_native_win_occlusion_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """cmd_start_engine must pass --disable-features=CalculateNativeWinOcclusion to Chrome."""
    import bridge.wsl_launcher as wsl_launcher

    fake_root = tmp_path / "occ_test"
    fake_root.mkdir(parents=True, exist_ok=True)
    (fake_root / "config.json").write_text(json.dumps({"host": "127.0.0.1", "port": 19891}), encoding="utf-8")

    captured_args: List[str] = []
    monkeypatch.setattr(wsl_launcher, "_ensure_bootstrap_js", lambda *_a, **_kw: None)
    monkeypatch.setattr(wsl_launcher, "ensure_bridge_running", lambda *_a, **_kw: {"ok": True})
    monkeypatch.setattr(wsl_proc, "sync_wsl_extension_mirror", lambda _r: r"C:\ext")
    monkeypatch.setattr(wsl_proc, "find_windows_browser_exe", lambda *_a, **_kw: ("/mnt/c/chrome.exe", r"C:\chrome.exe"))
    monkeypatch.setattr(wsl_proc, "resolve_wsl_windows_profile_dir", lambda *_a, **_kw: r"C:\prof\default")
    monkeypatch.setattr(wsl_launcher, "_win_op", lambda *_a, **_kw: {"ok": True, "pids": []})
    monkeypatch.setattr(
        wsl_launcher,
        "_launch_windows_browser",
        lambda _h, _p, _exe, _prof, args, **_kw: captured_args.extend(args) or True,
    )

    rc = wsl_launcher.cmd_start_engine(fake_root, off_screen=True, quiet=True)
    assert rc == 0
    assert "--disable-features=CalculateNativeWinOcclusion" in captured_args
    assert "--disable-background-timer-throttling" in captured_args


def test_ask_gemini_web_sh_supports_session_flag() -> None:
    """scripts/wsl/ask-gemini-web.sh must have valid bash syntax and parse --session & --timeout."""
    script = Path(__file__).resolve().parents[1] / "scripts" / "wsl" / "ask-gemini-web.sh"
    res = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    content = script.read_text(encoding="utf-8")
    assert "--session)" in content
    assert "--session=*)" in content
    assert 'cmd+=(--session "$session_id")' in content
    assert "--timeout)" in content
    assert "--timeout=*)" in content
    assert 'cmd+=(--timeout "$timeout_s")' in content


def test_wsl_launcher_systemd_user_spawn_and_stop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """ensure_bridge_running uses systemd-run --user when available and cmd_stop_bridge stops the unit."""
    import bridge.wsl_launcher as wsl_launcher

    fake_root = tmp_path / "sd_test"
    fake_root.mkdir(parents=True, exist_ok=True)
    (fake_root / "config.json").write_text(json.dumps({"host": "127.0.0.1", "port": 19892}), encoding="utf-8")

    run_cmds: List[List[str]] = []

    def fake_run(cmd, **_kw):
        run_cmds.append(list(cmd))
        if cmd[:3] == ["systemctl", "--user", "show"]:
            # D-Bus property order is not tied to -p argument order.
            if "ActiveState" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout="MainPID=55123\nActiveState=active\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="55123\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    health_calls = {"n": 0}

    def fake_http(_host, _port, _method, path, **_kw):
        if path == "/api/health":
            health_calls["n"] += 1
            return None if health_calls["n"] == 1 else {"ok": True, "extension_connected": True}
        return None

    monkeypatch.setattr(wsl_launcher, "_can_use_systemd_user", lambda: True)
    monkeypatch.setattr(wsl_launcher, "_resolve_persistent_wsl_interop", lambda: "/run/WSL/1_interop")
    monkeypatch.setattr(wsl_launcher, "_resolve_venv_python", lambda _r: "/fake/venv/bin/python")
    monkeypatch.setattr(wsl_launcher, "_http_json", fake_http)
    monkeypatch.setattr(wsl_proc, "find_listening_pids_for_port", lambda _p: [])
    monkeypatch.setattr(wsl_launcher.subprocess, "run", fake_run)
    monkeypatch.setattr(
        wsl_launcher.subprocess,
        "Popen",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("Popen must not run when systemd-run succeeds")),
    )

    health = wsl_launcher.ensure_bridge_running(fake_root, {"host": "127.0.0.1", "port": 19892}, quiet=True)
    assert health is not None and health.get("ok") is True
    assert (fake_root / "logs" / "bridge.pid").read_text(encoding="utf-8").strip() == "55123"

    sd_run_cmd = next(c for c in run_cmds if c[0] == "systemd-run")
    assert "--user" in sd_run_cmd
    assert "--collect" in sd_run_cmd
    assert any(arg.startswith("--unit=gemini-web-bridge-") for arg in sd_run_cmd)
    assert "--setenv=WSL_INTEROP=/run/WSL/1_interop" in sd_run_cmd
    assert "--property=KillMode=control-group" in sd_run_cmd

    # cmd_stop_bridge stops the systemd unit and removes bridge.pid
    rc = wsl_launcher.cmd_stop_bridge(fake_root)
    assert rc == 0
    assert any(c[:3] == ["systemctl", "--user", "stop"] for c in run_cmds)
    assert not (fake_root / "logs" / "bridge.pid").exists()


def test_wsl_launcher_start_engine_wait_extension(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """start-engine --wait-extension polls /api/health until extension_connected becomes True."""
    import bridge.wsl_launcher as wsl_launcher

    fake_root = tmp_path / "wait_ext_test"
    fake_root.mkdir(parents=True, exist_ok=True)
    (fake_root / "config.json").write_text(json.dumps({"host": "127.0.0.1", "port": 19893}), encoding="utf-8")

    monkeypatch.setattr(wsl_launcher, "_ensure_bootstrap_js", lambda *_a, **_kw: None)
    monkeypatch.setattr(wsl_launcher, "ensure_bridge_running", lambda *_a, **_kw: {"ok": True, "extension_connected": False})
    monkeypatch.setattr(wsl_proc, "sync_wsl_extension_mirror", lambda _r: r"C:\ext")
    monkeypatch.setattr(wsl_proc, "find_windows_browser_exe", lambda *_a, **_kw: ("/mnt/c/chrome.exe", r"C:\chrome.exe"))
    monkeypatch.setattr(wsl_proc, "resolve_wsl_windows_profile_dir", lambda *_a, **_kw: r"C:\prof\default")
    monkeypatch.setattr(wsl_launcher, "_win_op", lambda *_a, **_kw: {"ok": True, "pids": []})
    monkeypatch.setattr(wsl_launcher, "_launch_windows_browser", lambda *_a, **_kw: True)
    monkeypatch.setattr(wsl_launcher.time, "sleep", lambda _s: None)

    polls = {"n": 0}

    def fake_http(_host, _port, _method, path, **_kw):
        if path == "/api/health":
            polls["n"] += 1
            return {"ok": True, "extension_connected": polls["n"] >= 3, "active_profile": "default"}
        return None

    monkeypatch.setattr(wsl_launcher, "_http_json", fake_http)
    rc = wsl_launcher.cmd_start_engine(fake_root, off_screen=True, quiet=True, wait_extension_s=5.0)
    assert rc == 0
    assert polls["n"] == 3

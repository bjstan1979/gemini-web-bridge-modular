"""Regression and failure-mode tests for browser window visibility, off-screen rescue, and taskbar restoration."""

from __future__ import annotations

import base64
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List

import pytest
from fastapi.testclient import TestClient

import bridge.server as srv
from bridge import wsl_launcher, wsl_proc

ROOT = Path(__file__).resolve().parent.parent


def test_window_rescue_javascript() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for extension window rescue tests")
    result = subprocess.run(
        [node, str(ROOT / "tests" / "test_window_rescue.cjs")],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert "all window rescue checks passed" in result.stdout


def test_win_helper_go_bounds_and_show_sequence() -> None:
    go_src = (ROOT / "win-helper" / "main.go").read_text(encoding="utf-8")
    assert "computeVisibleWindowRect(work, cur)" in go_src
    assert "hwndTop" in go_src
    assert "restoreFocus(int64(h))" in go_src
    assert "hwndTopMost" in go_src and "hwndNoTopMost" in go_src
    # The show branch must not leave the window stuck at HWND_BOTTOM with swpNoZOrder.
    show_section = go_src.split('} else if act == "show" {', 1)[1].split("nowHidden = false", 1)[0]
    assert "swpNoZOrder" not in show_section
    assert "swpShowWindow|swpFrameChanged" in show_section

    go_bin = shutil.which("go")
    if go_bin:
        res = subprocess.run(
            [go_bin, "test", "-v", "./..."],
            cwd=ROOT / "win-helper",
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert "TestComputeVisibleWindowRect" in res.stdout


def test_hide_browser_with_retry_conditions(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: List[float] = []
    monkeypatch.setattr(wsl_launcher.time, "sleep", lambda s: sleeps.append(s))

    # Condition 1: Happy path succeeds on first attempt with zero sleeps
    calls = 0

    def immediate_ok(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"ok": True, "windows": 1, "hidden": True}

    monkeypatch.setattr(wsl_launcher, "_http_json", immediate_ok)
    assert wsl_launcher._hide_browser_with_retry("127.0.0.1", 18765, None) is True
    assert calls == 1
    assert sleeps == []

    # Condition 2: Cold-start race (0 windows, then timeout None, then 1 window found on attempt 3)
    responses = [
        {"ok": False, "windows": 0, "hidden": False},
        None,
        {"ok": True, "windows": 1, "hidden": True},
    ]
    idx = 0

    def flaky_then_ok(*args: Any, **kwargs: Any) -> Any:
        nonlocal idx
        r = responses[idx]
        idx += 1
        return r

    monkeypatch.setattr(wsl_launcher, "_http_json", flaky_then_ok)
    sleeps.clear()
    assert wsl_launcher._hide_browser_with_retry("127.0.0.1", 18765, {"x-goog-api-key": "tok"}, max_attempts=5, retry_delay_s=0.4) is True
    assert idx == 3
    assert sleeps == [0.4, 0.4]

    # Condition 3: Persistent external failure returns False cleanly without raising
    monkeypatch.setattr(wsl_launcher, "_http_json", lambda *a, **kw: None)
    sleeps.clear()
    assert wsl_launcher._hide_browser_with_retry("127.0.0.1", 18765, None, max_attempts=3, retry_delay_s=0.2) is False
    assert sleeps == [0.2, 0.2]


def test_start_engine_window_position_overrides_poisoned_preferences(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "config.json").write_text('{"host":"127.0.0.1","port":18765,"profiles":{"active":"default"}}\n', encoding="utf-8")
    (tmp_path / "secrets.json").write_text('{"bridge_token":"gwb_test_tok"}\n', encoding="utf-8")
    (tmp_path / "extension" / "src" / "shared").mkdir(parents=True)

    monkeypatch.setattr(wsl_launcher, "ensure_bridge_running", lambda *a, **kw: {"ok": True})
    monkeypatch.setattr(wsl_launcher, "_account_split_or_refuse", lambda *a, **kw: ([], []))
    monkeypatch.setattr(wsl_proc, "find_windows_browser_exe", lambda *a, **kw: ("/mnt/c/msedge.exe", r"C:\msedge.exe"))
    monkeypatch.setattr(wsl_proc, "resolve_wsl_windows_profile_dir", lambda *a, **kw: r"C:\profiles\default")
    monkeypatch.setattr(wsl_proc, "sync_wsl_extension_mirror", lambda *a, **kw: r"C:\ext")

    launched_args: List[List[str]] = []
    monkeypatch.setattr(
        wsl_launcher,
        "_launch_windows_browser",
        lambda host, port, exe, pdir, args, **kw: launched_args.append(list(args)),
    )

    assert wsl_launcher.cmd_start_engine(tmp_path, off_screen=False, quiet=True) == 0
    assert "--window-position=120,60" in launched_args[-1]
    assert "--window-position=-2400,-2400" not in launched_args[-1]

    assert wsl_launcher.cmd_start_engine(tmp_path, off_screen=True, quiet=True) == 0
    assert "--window-position=-2400,-2400" in launched_args[-1]
    assert "--window-position=120,60" not in launched_args[-1]

    ps_start = (ROOT / "scripts" / "Start-Engine.ps1").read_text(encoding="utf-8-sig")
    assert '"--window-position=120,60"' in ps_start


def test_server_and_powershell_show_on_monitor_and_state_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wsl_proc, "is_wsl", lambda: True)
    monkeypatch.setattr(wsl_proc, "find_powershell_exe", lambda: "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe")
    monkeypatch.setattr(
        wsl_proc,
        "resolve_wsl_windows_profile_dir",
        lambda *a, **kw: r"C:\Users\Alice\AppData\Local\gemini-web-bridge-cli\profiles\default",
    )
    monkeypatch.setattr(srv.state, "config", {**srv.state.config, "profiles": {"active": "default", "items": {"default": {}}}})
    srv.state.browser_windows_visible = False

    captured_ps: List[str] = []

    def fake_run(cmd: List[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        decoded = base64.b64decode(cmd[-1]).decode("utf-16-le")
        captured_ps.append(decoded)
        hidden = "False" if "$act = 'show'" in decoded else "True"
        return subprocess.CompletedProcess(cmd, 0, stdout=f"COUNT=1;HIDDEN={hidden}\n", stderr="")

    monkeypatch.setattr(srv.subprocess, "run", fake_run)

    with TestClient(srv.app) as client:
        r_show = client.post("/api/browser/visibility", json={"action": "show"})
        assert r_show.status_code == 200
        assert r_show.json() == {"ok": True, "windows": 1, "hidden": False, "error": ""}
        assert srv.state.browser_windows_visible is True

        r_hide = client.post("/api/browser/visibility", json={"action": "hide"})
        assert r_hide.status_code == 200
        assert r_hide.json() == {"ok": True, "windows": 1, "hidden": True, "error": ""}
        assert srv.state.browser_windows_visible is False

    ps_script = captured_ps[0]
    assert "ShowOnMonitor" in ps_script
    assert "SystemParametersInfo" in ps_script
    assert "RestoreFocus" in ps_script
    assert "IsIconic" in ps_script
    assert "SetWindowPos($h, [IntPtr](1), -2400, -2400, 1280, 900, 0x0010)" in ps_script

    worker_ps = wsl_proc._RESIDENT_WORKER_PS
    assert "ShowOnMonitor" in worker_ps
    assert "SystemParametersInfo" in worker_ps
    assert "IsIconic" in worker_ps

    launch_all = (ROOT / "scripts" / "Launch-All.ps1").read_text(encoding="utf-8-sig")
    assert "$hideAttempt -lt 5" in launch_all
    assert "([int]$hideJson.windows -gt 0)" in launch_all

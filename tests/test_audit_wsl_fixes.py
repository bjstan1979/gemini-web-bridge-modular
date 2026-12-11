"""Focused regressions for the WSL/Windows integration audit (section D)."""

from __future__ import annotations

import base64
import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

from bridge import wsl_launcher
from bridge import wsl_proc

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _clear_wsl_caches() -> None:
    wsl_proc.clear_path_caches()
    yield
    wsl_proc.clear_path_caches()


# H8 -------------------------------------------------------------------------


def test_parse_systemctl_show_output_ordered_and_reordered() -> None:
    assert wsl_launcher._parse_systemctl_show_output("ActiveState=active\nMainPID=55123\n") == {
        "ActiveState": "active",
        "MainPID": "55123",
    }
    # Real systemd output follows D-Bus property order, not -p argument order.
    assert wsl_launcher._parse_systemctl_show_output(
        "MainPID=55123\nActiveState=active\nLoadState=loaded\n"
    ) == {"ActiveState": "active", "MainPID": "55123", "LoadState": "loaded"}
    assert wsl_launcher._parse_systemctl_show_output("ActiveState=inactive\n") == {
        "ActiveState": "inactive"
    }
    assert wsl_launcher._parse_systemctl_show_output("") == {}


def test_stop_bridge_systemd_unit_uses_key_value_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "systemctl_reorder"
    root.mkdir()
    calls: List[List[str]] = []

    def fake_run(cmd: List[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        if cmd[:4] == ["systemctl", "--user", "show", "-p"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="MainPID=55123\nActiveState=active\n", stderr=""
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(wsl_launcher, "_can_use_systemd_user", lambda: True)
    monkeypatch.setattr(wsl_launcher.subprocess, "run", fake_run)
    assert wsl_launcher._stop_bridge_systemd_unit(root) == 55123
    show = next(c for c in calls if "show" in c)
    assert "--value" not in show
    assert any(c[:3] == ["systemctl", "--user", "stop"] for c in calls)


def test_stop_bridge_systemd_unit_zero_pid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "systemctl_zero"
    root.mkdir()
    monkeypatch.setattr(wsl_launcher, "_can_use_systemd_user", lambda: True)
    monkeypatch.setattr(
        wsl_launcher.subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(
            cmd, 0, stdout="MainPID=0\nActiveState=inactive\n", stderr=""
        ),
    )
    assert wsl_launcher._stop_bridge_systemd_unit(root) is None


# M15 ------------------------------------------------------------------------


def test_sync_wsl_extension_mirror_repairs_deleted_mirror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GWB_WSL_WIN_LOCALAPPDATA", r"C:\Users\Alice\AppData\Local")
    repo = tmp_path / "repo"
    src = repo / "extension"
    (src / "src").mkdir(parents=True)
    (src / "manifest.json").write_text('{"version":"1.0"}', encoding="utf-8")
    (src / "src" / "boot.js").write_text("console.log(1);", encoding="utf-8")
    monkeypatch.setattr(
        wsl_proc,
        "wsl_to_windows_path",
        lambda p: r"\\wsl.localhost\Ubuntu" + str(Path(p).resolve()).replace("/", "\\"),
    )
    fake_ntfs = tmp_path / "fake_c"
    monkeypatch.setattr(
        wsl_proc,
        "windows_to_wsl_path",
        lambda w: str(fake_ntfs / w[3:].replace("\\", "/")) if w.startswith("C:\\") else None,
    )

    wsl_proc.sync_wsl_extension_mirror(repo)
    mirror = (
        fake_ntfs
        / "Users"
        / "Alice"
        / "AppData"
        / "Local"
        / "gemini-web-bridge-cli"
        / "extension"
        / wsl_proc.project_slug(repo)
    )
    assert (mirror / "manifest.json").is_file()

    # Saved ext4 manifest is unchanged, but the NTFS mirror lost its files.
    for path in sorted(mirror.rglob("*"), reverse=True):
        if path.is_file():
            path.unlink()
    for path in sorted(mirror.rglob("*"), reverse=True):
        if path.is_dir():
            path.rmdir()

    wsl_proc.sync_wsl_extension_mirror(repo)
    assert (mirror / "manifest.json").read_text(encoding="utf-8") == '{"version":"1.0"}'
    assert (mirror / "src" / "boot.js").read_text(encoding="utf-8") == "console.log(1);"


# H10 ------------------------------------------------------------------------


def test_launcher_fallback_quotes_powershell_start_process_args(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: List[List[str]] = []

    def fake_run(cmd: List[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(wsl_proc, "find_powershell_exe", lambda: "/mnt/c/powershell.exe")
    monkeypatch.setattr(wsl_launcher, "_post_json", lambda *_a, **_kw: (None, None))
    monkeypatch.setattr(wsl_launcher.subprocess, "run", fake_run)

    args = [
        r"--user-data-dir=C:\Users\Alice\My Profiles\default",
        r'--load-extension=C:\Users\Alice\Ext "quoted"',
        "https://gemini.google.com/app",
    ]
    wsl_launcher._launch_windows_browser(
        "127.0.0.1", 18765, r"C:\Program Files\Chrome\chrome.exe", r"C:\My Profiles", args
    )
    assert len(calls) == 1
    ps = base64.b64decode(calls[0][-1]).decode("utf-16-le")
    assert '-ArgumentList @(' in ps
    assert "'\"--user-data-dir=C:\\Users\\Alice\\My Profiles\\default\"'" in ps
    assert '\\"quoted\\"' in ps
    assert "'\"https://gemini.google.com/app\"'" in ps


# L10 ------------------------------------------------------------------------


def test_ensure_bridge_running_failure_surfaces_clear_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg: Dict[str, Any] = {"host": "127.0.0.1", "port": 18766}
    monkeypatch.setattr(wsl_launcher, "_http_json", lambda *_a, **_kw: None)
    monkeypatch.setattr(wsl_proc, "find_listening_pids_for_port", lambda _port: [])
    monkeypatch.setattr(wsl_launcher, "_can_use_systemd_user", lambda: False)
    monkeypatch.setattr(wsl_launcher.time, "sleep", lambda _s: None)
    class FakeProc:
        pid = 4242

    monkeypatch.setattr(wsl_launcher.subprocess, "Popen", lambda *_a, **_kw: FakeProc())
    monkeypatch.setattr(wsl_launcher, "_resolve_venv_python", lambda _root: "/fake/python")
    with pytest.raises(SystemExit) as exc:
        wsl_launcher._require_bridge_health(wsl_launcher.ensure_bridge_running(tmp_path, cfg, quiet=True))
    assert exc.value.code == 1
    assert "failed to become healthy" in capsys.readouterr().err


# Static checks: Go and PowerShell cannot be compiled/executed on this Linux host. ---------


def test_static_windows_scripts_and_go_guards() -> None:
    stop_bridge = (REPO / "scripts" / "Stop-Bridge.ps1").read_text(encoding="utf-8-sig")
    assert "$Root.ToLower()" not in stop_bridge  # prefix-overlap kill fixed
    assert "Test-ProjectBridgeProcess" in stop_bridge
    assert "$p.ProcessName -like \"python*\"" in stop_bridge
    assert "Test-ProjectBridgeProcess -TargetPid $targetPid" in stop_bridge

    start_engine = (REPO / "scripts" / "Start-Engine.ps1").read_text(encoding="utf-8-sig")
    assert "pathlib.Path(r'$SecretsPath')" not in start_engine
    assert "os.environ['GWB_SECRETS_PATH']" in start_engine
    assert "$env:GWB_SECRETS_PATH = $SecretsPath" in start_engine
    assert "$cfg.profiles.root_dir" in start_engine

    for name in ("Start-Engine.ps1", "Open-Companion.ps1", "wsl_proc.py"):
        if name.endswith(".ps1"):
            text = (REPO / "scripts" / name).read_text(encoding="utf-8-sig")
            assert "function Quote-Arg" in text
            assert "Quote-Arg $a" in text
    worker = (REPO / "bridge" / "wsl_proc.py").read_text(encoding="utf-8")
    assert "function Quote-Arg" in worker
    assert "$quotedArgs = @()" in worker

    stop_all = (REPO / "scripts" / "Stop-All.ps1").read_text(encoding="utf-8-sig")
    assert "$cfg.profiles.root_dir" in stop_all
    assert "TrimEnd('\\') + '\\'" in stop_all

    launch_all = (REPO / "scripts" / "Launch-All.ps1").read_text(encoding="utf-8-sig")
    assert "$cfg.profiles.root_dir" in launch_all
    assert "x-goog-api-key" in launch_all
    assert "$env:GWB_TOKEN" in launch_all

    for rel in ("scripts/wsl/start-bridge-cli.sh", "scripts/mac/start-bridge-cli.sh"):
        assert 'export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"' in (REPO / rel).read_text(
            encoding="utf-8"
        )

    go = (REPO / "win-helper" / "main.go").read_text(encoding="utf-8")
    assert "procWaitForSingleObject" in go
    assert "waitTimeout" in go
    assert "readLen := bufLen * 2" in go
    assert "strings.EqualFold(cmd[j:j+len(marker)], marker)" in go
    assert "procIsIconic.Call(h)" in go
    assert "r.Left <= -2400 || r.Top <= -2400" in go
    assert "force_killed" in go
    assert "procTerminateProcess.Call(p.handle, 1)" in go

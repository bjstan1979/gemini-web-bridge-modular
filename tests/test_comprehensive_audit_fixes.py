"""Regression tests verifying fixes from the comprehensive source code audit."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Dict, List

import pytest
from fastapi.testclient import TestClient

from bridge import mac_proc, server as srv
from bridge.features.checkpoint import create_checkpoint, restore_checkpoint
from bridge.features.context_inject import expand_prompt_mentions
from bridge.features.updater import check_for_updates, is_newer_version
from bridge.media_store import OPENABLE_MEDIA_EXTS, MediaStore
from bridge.sdk import GeminiBridgeClient, _positive_timeout, _same_origin


def test_media_store_blocks_case_insensitive_index_and_svg(tmp_path: Path) -> None:
    store = MediaStore(tmp_path)
    (tmp_path / "_index.json").write_text("[]", encoding="utf-8")
    assert store.resolve_safe_path("_index.json") is None
    assert store.resolve_safe_path("_INDEX.JSON") is None
    assert store.resolve_safe_path("_Index.json") is None
    assert ".svg" not in OPENABLE_MEDIA_EXTS
    svg = tmp_path / "xss.svg"
    svg.write_text("<svg onload=alert(1)></svg>", encoding="utf-8")
    assert store.resolve_openable_path("xss.svg") is None


def test_media_store_strips_unicode_smart_quotes_and_encodes_urls(tmp_path: Path) -> None:
    store = MediaStore(tmp_path)
    rec = store.save_downloaded_file(b"hello", filename="evil\u2019;calc#.txt", mime_type="text/plain")
    assert "\u2019" not in rec["filename"]
    assert ";" not in rec["filename"]
    assert "#" not in rec["http_url"]
    assert not rec["file_url"].startswith("file:////")


def test_open_local_path_wsl_uses_env_var_not_interpolated_string(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bridge import wsl_proc

    sample = tmp_path / "pic.png"
    sample.write_bytes(b"png")
    monkeypatch.setattr(srv.sys, "platform", "linux")
    monkeypatch.setattr(wsl_proc, "is_wsl", lambda: True)
    monkeypatch.setattr(wsl_proc, "wsl_to_windows_path", lambda _p: "C:\\Temp\\evil\u2019;calc.png")
    monkeypatch.setattr(wsl_proc, "find_powershell_exe", lambda: "/mnt/c/Windows/System32/powershell.exe")

    captured: List[Dict[str, Any]] = []
    monkeypatch.setattr(
        srv.subprocess,
        "Popen",
        lambda cmd, **kw: captured.append({"cmd": cmd, "env": kw.get("env")}) or object(),
    )

    ok, err = srv.open_local_path(sample)
    assert ok is True and err == ""
    assert len(captured) == 1
    assert captured[0]["env"]["GWB_OPEN_TARGET"] == "C:\\Temp\\evil\u2019;calc.png"


def test_launch_browser_rejects_dangerous_chromium_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    from bridge import wsl_proc

    monkeypatch.setattr(wsl_proc, "is_wsl", lambda: True)
    monkeypatch.setattr(wsl_proc, "resolve_wsl_windows_profiles_root", lambda *_a, **_kw: r"C:\Users\Alice\profiles")
    monkeypatch.setattr(
        wsl_proc,
        "resolve_wsl_windows_profile_dir",
        lambda _root, prof, _cfg: rf"C:\Users\Alice\profiles\{prof}",
    )
    monkeypatch.setattr(srv, "_other_account_pids", lambda *_a, **_kw: [])

    headers = {"x-goog-api-key": srv.state.token}
    exe = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
    allowed = r"C:\Users\Alice\profiles\default"
    with TestClient(srv.app) as client:
        for bad_flag in (
            "--gpu-launcher=calc.exe",
            "--renderer-cmd-prefix=cmd /c calc",
            "--remote-debugging-port=9222",
            "--no-sandbox",
        ):
            r = client.post(
                "/api/wsl/win-op",
                json={"op": "launch_browser", "exe": exe, "profile_dir": allowed, "args": [bad_flag]},
                headers=headers,
            )
            assert r.status_code == 400, f"Expected 400 for {bad_flag}, got {r.status_code}"


def test_flash_lite_whitespace_prompt_does_not_crash() -> None:
    headers = {"x-goog-api-key": srv.state.token}
    with TestClient(srv.app) as client:
        r = client.post(
            "/v1beta/models/gemini-2.5-flash-lite:generateContent",
            json={"contents": [{"role": "user", "parts": [{"text": "   \n  "}]}]},
            headers=headers,
        )
        assert r.status_code == 200
        body = r.json()
        assert body["candidates"][0]["content"]["parts"][0]["text"] == "Gemini Web Session"


def test_openai_and_gemini_malformed_json_returns_400() -> None:
    headers = {"x-goog-api-key": srv.state.token, "Content-Type": "application/json"}
    with TestClient(srv.app) as client:
        r1 = client.post("/v1/chat/completions", content=b"{bad json", headers=headers)
        assert r1.status_code == 400
        r2 = client.post("/v1/chat/completions", content=b"[]", headers=headers)
        assert r2.status_code == 400
        r3 = client.post("/v1beta/models/gemini-web:generateContent", content=b"{bad", headers=headers)
        assert r3.status_code == 400


def test_restore_checkpoint_dirty_tree_preserves_branch_head(tmp_path: Path) -> None:
    def git(*args: str) -> str:
        proc = subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True)
        return proc.stdout.strip()

    git("init")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    f = tmp_path / "app.txt"
    f.write_text("v1\n", encoding="utf-8")
    git("add", "app.txt")
    git("commit", "-m", "initial")
    initial_head = git("rev-parse", "HEAD")

    # Dirty working tree change
    f.write_text("v2-dirty\n", encoding="utf-8")
    ok, _msg, info = create_checkpoint(tmp_path, note="before edit")
    assert ok and info is not None

    # Further destructive edit
    f.write_text("v3-broken\n", encoding="utf-8")

    ok_r, msg_r = restore_checkpoint(tmp_path, info.checkpoint_id)
    assert ok_r, msg_r
    assert f.read_text(encoding="utf-8") == "v2-dirty\n"
    # Branch HEAD must still be initial_head, NOT the synthetic stash merge commit
    assert git("rev-parse", "HEAD") == initial_head


def test_sdk_no_token_in_client_headers_and_timeout_validation() -> None:
    client = GeminiBridgeClient(base_url="http://127.0.0.1:18765", token="secret-tok", timeout=10.0)
    try:
        assert "x-goog-api-key" not in client._client.headers
        assert _same_origin("//evil.example/file", "http://127.0.0.1:18765") is False
        assert _same_origin("/api/media/x.png", "http://127.0.0.1:18765") is True
    finally:
        client.close()

    with pytest.raises(Exception):
        _positive_timeout("inf")
    with pytest.raises(ValueError):
        GeminiBridgeClient(base_url="http://127.0.0.1:18765", token="t", timeout=float("inf"))


def test_context_inject_blocks_secrets_and_outside_cwd(tmp_path: Path) -> None:
    sub = tmp_path / "repo"
    sub.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret-outside", encoding="utf-8")
    sec = sub / "secrets.json"
    sec.write_text('{"bridge_token":"abc"}', encoding="utf-8")

    res1 = expand_prompt_mentions(f"check @file:{sec}", sub)
    assert not res1.injected_files
    assert any("敏感文件" in w for w in res1.warnings)

    res2 = expand_prompt_mentions(f"check @file:{outside}", sub, restrict_to_cwd=True)
    assert not res2.injected_files
    assert any("工作区外" in w for w in res2.warnings)


def test_updater_semver_prerelease_and_force_check_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bridge.features import updater as upd_mod

    assert is_newer_version("1.4.0", "1.4.0-rc1") is True
    assert is_newer_version("1.4.0-rc1", "1.4.0") is False
    assert is_newer_version("1.4.0-rc2", "1.4.0-rc1") is True

    # Seed cache then force=True with failing fetch must return error, not stale cache
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "update_check.json").write_text(
        json.dumps({"checked_at": 9999999999.0, "latest_version": "1.0.0", "release_url": ""}),
        encoding="utf-8",
    )

    def boom(*_a: Any, **_kw: Any) -> Dict[str, Any]:
        raise RuntimeError("network down")

    res = check_for_updates(tmp_path, force=True, fetch_fn=boom)
    assert "network down" in res.error


def test_mac_proc_username_with_sh_not_false_negative() -> None:
    assert mac_proc.is_browser_command("/Users/josh/bin/chromium --user-data-dir=/tmp/p") is True
    assert mac_proc.is_browser_command("/bin/bash -c 'chromium --user-data-dir=/tmp/p'") is False
    assert (
        mac_proc.extract_user_data_dir("/usr/bin/chromium --user-data-dir=/tmp/myprof about:blank")
        == "/tmp/myprof"
    )


def test_extension_prototype_pollution_guard() -> None:
    script = """
    const fs = require('fs');
    const vm = require('vm');
    const code = fs.readFileSync('extension/src/shared/config.js', 'utf8');
    const sb = { self: {}, globalThis: {} };
    sb.self = sb; sb.globalThis = sb;
    vm.runInNewContext(code, sb);
    sb.AAConfig.sanitizeConfig(JSON.parse('{"__proto__":{"polluted":true}}'));
    if (({}).polluted === true) process.exit(1);
    """
    subprocess.run(["node", "-e", script], check=True)

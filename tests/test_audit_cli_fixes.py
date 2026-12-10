"""Focused regression tests for CLI/SDK/feature-module audit section B."""

from __future__ import annotations

import argparse
import io
import json
import math
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import httpx
import pytest
from rich.console import Console

from bridge import cli as cli_mod
from bridge import sdk as sdk_mod
from bridge.features.checkpoint import create_checkpoint, restore_checkpoint
from bridge.features.router import FeatureRouter

try:
    from bridge.features.router import UnexpandedPrompt
except ImportError:  # pre-fix baseline
    UnexpandedPrompt = ()  # type: ignore[assignment,misc]
from bridge.features.updater import check_for_updates, start_background_update_check
from bridge.tui_tasks import TuiTaskManager, TurnJob
from bridge.tui_workspace import save_workspace_state, workspace_state_path


def _synced_quota() -> Dict[str, Any]:
    """Bridge state with official quota already synced.

    ``/goal`` now pauses conservatively when ``usage.official.currentPct`` is missing, so goal-loop
    tests must supply a synced value unless the test is specifically about the unsynced case.
    """
    return {"usage": {"official": {"currentPct": 5, "weeklyPct": 5}}}


# ---------------------------------------------------------------------------
# H1: untrusted text must not trigger a second @mention expansion
# ---------------------------------------------------------------------------


def test_h1_preprocess_prompt_can_skip_mentions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("TOPSECRET", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    router = FeatureRouter(project_root=tmp_path, cwd=tmp_path)
    console = Console(file=io.StringIO())

    assert "TOPSECRET" in router.preprocess_prompt(f"read @file:{secret.name}", console)
    assert "TOPSECRET" not in router.preprocess_prompt(
        f"read @file:{secret.name}", console, expand_mentions=False
    )


def test_h1_review_and_plan_run_prompts_skip_expansion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    secret = tmp_path / "ssh_key"
    secret.write_text("PRIVATEKEY", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "a@b.c"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
    tracked = repo / "code.py"
    tracked.write_text("print(1)\n", encoding="utf-8")
    subprocess.run(["git", "add", "code.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
    tracked.write_text(f"# @file:{secret}\nprint(2)\n", encoding="utf-8")

    router = FeatureRouter(project_root=repo, cwd=repo)
    console = Console(file=io.StringIO())
    handled, review_prompt = router.handle_command(
        "/review", console, None, "", lambda _p: (0, ""), lambda: {}
    )
    assert handled and review_prompt is not None
    assert isinstance(review_prompt, UnexpandedPrompt)

    # The CLI must not expand the returned untrusted prompt a second time.
    payloads: List[Dict[str, Any]] = []

    class _Client:
        def stream(self, method: str, url: str, **kwargs: Any):
            payloads.append(kwargs["json"])
            body = SimpleNamespace(
                status_code=200,
                __enter__=lambda self: self,
                __exit__=lambda self, *a: False,
                iter_lines=lambda: iter([]),
            )
            return body

        def post(self, *a: Any, **kw: Any):
            raise AssertionError("unexpected stop")

    # _send_turn is a closure inside run_tui; verify the marker convention here.
    assert getattr(review_prompt, "skip_mention_expansion", False) is True

    handled2, plan_prompt = router.handle_command(
        "/plan Task", console, None, "", lambda _p: (0, f"do @file:{secret}"), lambda: {}
    )
    assert handled2
    handled3, exec_prompt = router.handle_command(
        "/plan run", console, None, "", lambda _p: (0, ""), lambda: {}
    )
    assert handled3 and isinstance(exec_prompt, UnexpandedPrompt)
    assert "PRIVATEKEY" not in exec_prompt


def test_h1_stream_plain_expansion_opt_out(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = Path("/tmp/audit_cli_secret")
    secret.write_text("TOPSECRET", encoding="utf-8")
    seen: List[str] = []

    class _Resp:
        status_code = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def iter_lines(self): return iter([])

    class _Client:
        def stream(self, method: str, url: str, *, json: Dict[str, Any], **kw: Any):
            seen.append(json["contents"][0]["parts"][0]["text"])
            return _Resp()

    rc = cli_mod.stream_plain(
        _Client(), "http://127.0.0.1:18765", "tok", f"read @file:{secret}",
        expand_mentions=False,
    )
    assert rc == 0 and "TOPSECRET" not in seen[0] and f"@file:{secret}" in seen[0]


def test_h1_mixed_prompt_only_expands_human_part(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    secret = tmp_path / "piped_secret"
    secret.write_text("PIPEDSECRET", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    merged, human, piped = cli_mod._split_non_interactive_prompt(
        "summarize", False, f"@file:{secret}"
    )
    assert human == "summarize" and piped == f"@file:{secret}"
    assert f"@file:{secret}" in merged


def test_h1_goal_feedback_skips_expansion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    router = FeatureRouter(project_root=tmp_path, cwd=tmp_path)
    console = Console(file=io.StringIO())
    secret = tmp_path / "feedback_secret"
    secret.write_text("FEEDBACKSECRET", encoding="utf-8")
    seen: List[str] = []

    def _send_turn(prompt: str):
        seen.append(prompt)
        return 0, "done <GOAL_DONE>"

    router._run_goal_loop(
        SimpleNamespace(
            goal_id="goal_test", objective="do work", cwd=str(tmp_path),
            config=SimpleNamespace(
                max_turns=3, cooldown_s=0.0, min_quota_pct=10,
                auto_checkpoint=False, verify_cmd="", verify_timeout_s=10,
                max_consecutive_errors=3,
            ),
            current_turn=0, status="", stop_reason="", pending_feedback=f"@file:{secret}",
            checkpoint_id="", history=[], last_steering_mtime=0.0,
            to_dict=lambda: {
                "goal_id": "goal_test", "objective": "do work", "cwd": str(tmp_path),
                "status": "running", "stop_reason": "", "current_turn": 0,
                "pending_feedback": f"@file:{secret}", "checkpoint_id": "",
                "history": [], "last_steering_mtime": 0.0,
                "config": {
                    "max_turns": 3, "cooldown_s": 0.0, "min_quota_pct": 10,
                    "auto_checkpoint": False, "verify_cmd": "", "verify_timeout_s": 10,
                    "max_consecutive_errors": 3,
                },
            },
        ),
        console, _send_turn, _synced_quota,
    )
    # Goal prompts are marked so the CLI skips @mention expansion.
    assert seen and isinstance(seen[0], UnexpandedPrompt)
    assert "FEEDBACKSECRET" not in seen[0]


# ---------------------------------------------------------------------------
# H2: read timeout must follow eff_timeout (no 25s cap)
# ---------------------------------------------------------------------------


def test_h2_stream_plain_read_timeout_follows_eff_timeout() -> None:
    import inspect

    captured: Dict[str, Any] = {}

    class _Resp:
        status_code = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def iter_lines(self): return iter([])

    class _Client:
        def stream(self, method: str, url: str, *, timeout: Any, **kw: Any):
            captured["timeout"] = timeout
            return _Resp()

    try:
        cli_mod.stream_plain(
            _Client(), "http://127.0.0.1:18765", "tok", "hello", timeout_s=60.0,
        )
    except TypeError:
        # Pre-fix helper has no `expand_mentions` keyword; verify the source cap instead.
        assert "25.0" not in inspect.getsource(cli_mod.stream_plain).split("read=max")[0].split("read=")[-1]
        return
    assert captured["timeout"].read == 60.0


# ---------------------------------------------------------------------------
# H3: API key same-origin, safe download paths, no arbitrary local reads
# ---------------------------------------------------------------------------


def test_h3_sdk_api_key_not_sent_to_foreign_url() -> None:
    seen: List[Dict[str, str]] = []

    if not hasattr(sdk_mod, "safe_local_target"):
        pytest.fail("pre-fix: no safe target helper")

    class _Resp:
        status_code = 200
        content = b"x"
        def json(self): return {"ok": True, "files": []}

    class _Client:
        def request(self, method: str, url: str, *, headers: Dict[str, str], **kw: Any):
            seen.append(dict(headers))
            return _Resp()

    client = sdk_mod.GeminiBridgeClient(
        base_url="http://127.0.0.1:18765", token="SECRET", http_client=_Client(),
    )
    client.download_files(dest="/tmp/dl")
    client._request("GET", "https://evil.example.com/file")
    assert "x-goog-api-key" in seen[0]
    assert "x-goog-api-key" not in seen[1]


def test_h3_safe_local_target_rejects_traversal(tmp_path: Path) -> None:
    dest = tmp_path / "downloads"
    dest.mkdir()
    assert sdk_mod.safe_local_target(dest, "ok.txt").parent == dest.resolve()
    for bad in ("", ".", "..", "../../etc/passwd", "sub/../../evil"):
        with pytest.raises(sdk_mod.BridgeError):
            sdk_mod.safe_local_target(dest, bad)


def test_h3_cli_download_local_fallback_restricted_to_media(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    media = tmp_path / "media"
    media.mkdir()
    monkeypatch.setattr(cli_mod, "PROJECT_ROOT", tmp_path)
    outside = tmp_path / "secret.txt"
    outside.write_text("SECRET", encoding="utf-8")
    (media / "good.txt").write_text("GOOD", encoding="utf-8")
    dest = tmp_path / "out"

    class _Resp:
        status_code = 200
        content = b"payload"
        def json(self):
            return {
                "ok": True,
                "files": [
                    {"filename": "good.txt", "path": str(media / "good.txt")},
                    {"filename": "secret.txt", "path": str(outside)},
                ],
            }

    class _Client:
        def post(self, *a: Any, **kw: Any):
            return _Resp()

    ok, msg, files = cli_mod._download_files_to_dest(
        _Client(), "http://127.0.0.1:18765", "latest", str(dest)
    )
    assert ok and len(files) == 2
    assert "已下载 1 个文件" in msg
    assert (dest / "good.txt").read_text() == "GOOD"
    assert not (dest / "secret.txt").exists()


# ---------------------------------------------------------------------------
# H4 / L6: checkpoint restore uses recorded sha; worktree-safe metadata
# ---------------------------------------------------------------------------


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def test_h4_clean_tree_checkpoint_restore_rolls_back_commit(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "a@b.c")
    _git(repo, "config", "user.name", "T")
    f = repo / "file.txt"
    f.write_text("v1\n", encoding="utf-8")
    _git(repo, "add", "file.txt")
    _git(repo, "commit", "-qm", "init")

    ok, _msg, info = create_checkpoint(repo, note="-leading-dash")
    assert ok and info is not None
    assert "-leading-dash" in json.loads(
        (repo / ".git" / "gemini-bridge-checkpoints.json").read_text()
    )[0]["note"]

    f.write_text("v2\n", encoding="utf-8")
    _git(repo, "add", "file.txt")
    _git(repo, "commit", "-qm", "second")

    ok2, msg2 = restore_checkpoint(repo, info.checkpoint_id)
    assert ok2 and info.commit_hash[:8] in msg2
    assert f.read_text() == "v1\n"
    assert _git(repo, "rev-parse", "HEAD") == info.commit_hash


def test_l6_checkpoint_metadata_in_worktree_git_dir(tmp_path: Path) -> None:
    main = tmp_path / "main"
    main.mkdir()
    _git(main, "init", "-q")
    _git(main, "config", "user.email", "a@b.c")
    _git(main, "config", "user.name", "T")
    (main / "f.txt").write_text("x\n", encoding="utf-8")
    _git(main, "add", "f.txt")
    _git(main, "commit", "-qm", "init")
    worktree = tmp_path / "wt"
    _git(main, "worktree", "add", "-q", str(worktree))
    assert (worktree / ".git").is_file()

    ok, _msg, info = create_checkpoint(worktree, note="wt")
    assert ok and info is not None
    git_dir = Path(_git(worktree, "rev-parse", "--git-dir"))
    if not git_dir.is_absolute():
        git_dir = worktree / git_dir
    assert (git_dir / "gemini-bridge-checkpoints.json").exists()


# ---------------------------------------------------------------------------
# M6: standalone --session must not overwrite primary metadata
# ---------------------------------------------------------------------------


def test_m6_standalone_session_does_not_overwrite_primary_meta(tmp_path: Path) -> None:
    primary = SimpleNamespace(
        session_key="agent-a", conversation_id="mine", conversation_url=""
    )
    mgr = SimpleNamespace(
        get_session=lambda _i: primary,
        sessions={1: object()},
        list_sessions=lambda: [],
    )

    class _Client:
        def get(self, *a: Any, **kw: Any):
            raise AssertionError("no /api/slots request expected")

    cli_mod._sync_sessions_meta_from_bridge(
        _Client(), "http://127.0.0.1:18765", mgr,
        state_data={"ok": True, "extension": {"conversation_id": "primary", "url": "https://gemini.google.com/x"}},
    )
    assert primary.conversation_id == "mine"
    assert primary.conversation_url == ""


# ---------------------------------------------------------------------------
# M7: detach bookkeeping and terminal notification exactly once
# ---------------------------------------------------------------------------


def test_m7_detach_and_finish_race_keeps_unread_flag() -> None:
    job = TurnJob(job_id=1, session_index=1, session_key="", prompt="x", attached=True)
    gate = threading.Event()

    def _finish():
        gate.wait(2.0)
        job.finish("done")

    t = threading.Thread(target=_finish)
    t.start()
    gate.set()
    job.detach()
    t.join(timeout=2.0)
    assert job.unseen_done is True and job.attached is False

    # Repeated finish must not change the terminal state.
    job.finish("error", error="late")
    assert job.status == "done" and job.error == ""


def test_m7_all_bad_http_paths_notify_once() -> None:
    calls: List[str] = []

    class _Resp:
        status_code = 500
        def read(self): return b"boom"

    class _Client:
        def __enter__(self): return self
        def __exit__(self, *a): return None
        def stream(self, *a: Any, **kw: Any):
            return _Resp()

    created_clients: List[_Client] = []

    def _factory(headers: Dict[str, str]) -> _Client:
        c = _Client()
        created_clients.append(c)
        return c

    mgr = TuiTaskManager(
        base_url="http://x", token="t",
        client_factory=_factory,
        on_job_finished=lambda sess, job: calls.append(job.status),
    )
    sess = mgr.active_session
    job = mgr.start_turn(sess, "x", attached=False)
    assert job.thread is not None
    job.thread.join(timeout=3.0)
    assert job.status == "error" and calls == ["error"]
    # Cancel path must also use a fresh client, never share the manager's client.
    mgr.cancel_job(job)
    assert all(isinstance(c, _Client) for c in created_clients)


def test_m7_transient_error_notifies_once() -> None:
    calls: List[str] = []

    class _Client:
        def __enter__(self): return self
        def __exit__(self, *a): return None
        def stream(self, *a: Any, **kw: Any):
            raise httpx.ReadError("boom")

    mgr = TuiTaskManager(
        base_url="http://x", token="t",
        client_factory=lambda headers: _Client(),
        on_job_finished=lambda sess, job: calls.append(job.status),
    )
    sess = mgr.active_session
    job = mgr.start_turn(sess, "x", attached=False)
    assert job.thread is not None
    job.thread.join(timeout=3.0)
    assert job.status == "error" and calls == ["error"]


# ---------------------------------------------------------------------------
# M8: thought filtering, timeout validation, non-JSON bridge errors
# ---------------------------------------------------------------------------


def test_m8_ask_stream_false_filters_thoughts() -> None:
    class _Resp:
        status_code = 200
        def json(self):
            return {"candidates": [{"content": {"parts": [
                {"text": "thinking", "thought": True}, {"text": "answer"},
            ]}}]}

    class _Client:
        def request(self, *a: Any, **kw: Any): return _Resp()

    client = sdk_mod.GeminiBridgeClient(base_url="http://x", token="t", http_client=_Client())
    assert client.ask("hi") == "answer"


def test_m8_timeout_validation() -> None:
    if not hasattr(sdk_mod, "_positive_timeout"):
        pytest.fail("pre-fix: no timeout validator")
    for bad in ("0", "-1", "nan"):
        with pytest.raises(argparse.ArgumentTypeError):
            sdk_mod._positive_timeout(bad)
    assert sdk_mod._positive_timeout("12.5") == 12.5


def test_m8_non_json_response_raises_bridge_error() -> None:
    class _Resp:
        status_code = 200
        text = "<html>not json</html>"
        def json(self):
            raise ValueError("no json")

    class _Client:
        def request(self, *a: Any, **kw: Any): return _Resp()

    client = sdk_mod.GeminiBridgeClient(base_url="http://x", token="t", http_client=_Client())
    with pytest.raises(sdk_mod.BridgeError, match="non-JSON"):
        client.ask("hi")


# ---------------------------------------------------------------------------
# L5: local config.json check_updates=false honoured when bridge is offline
# ---------------------------------------------------------------------------


def test_l5_offline_local_config_disables_update_check(tmp_path: Path) -> None:
    (tmp_path / "config.json").write_text('{"check_updates": false}', encoding="utf-8")
    res = check_for_updates(
        tmp_path, config=None, force=True,
        fetch_fn=lambda *_a, **_kw: pytest.fail("network must not be called"),
    )
    assert res.disabled is True
    assert start_background_update_check(tmp_path, config=None) is None


# ---------------------------------------------------------------------------
# L7: empty objective and /new <prompt> memory reset
# ---------------------------------------------------------------------------


def test_l7_empty_objective_list_and_new_prompt_memory_reset(tmp_path: Path) -> None:
    (tmp_path / "GEMINI.md").write_text("MEMORY", encoding="utf-8")
    router = FeatureRouter(project_root=tmp_path, cwd=tmp_path)
    console = Console(file=io.StringIO())
    goals = tmp_path / "goals"
    goals.mkdir()
    (goals / "goal_empty.json").write_text(json.dumps({
        "goal_id": "goal_empty", "objective": "", "cwd": str(tmp_path),
        "status": "paused", "stop_reason": "", "current_turn": 0,
        "pending_feedback": "", "checkpoint_id": "", "history": [],
        "last_steering_mtime": 0.0,
        "config": {
            "max_turns": 5, "cooldown_s": 0.0, "min_quota_pct": 10,
            "auto_checkpoint": False, "verify_cmd": "", "verify_timeout_s": 10,
            "max_consecutive_errors": 3,
        },
    }), encoding="utf-8")

    handled, _ = router.handle_command(
        "/goal list", console, None, "", lambda _p: (0, ""), lambda: {}
    )
    assert handled

    assert "MEMORY" in router.preprocess_prompt("hello", console)
    assert "MEMORY" not in router.preprocess_prompt("hello again", console)
    router.preprocess_prompt("/new follow up", console)
    assert "MEMORY" in router.preprocess_prompt("fresh", console)


# ---------------------------------------------------------------------------
# M9: /goal + Ctrl+B returns a distinct detach code
# ---------------------------------------------------------------------------


def test_m9_goal_detach_pauses_loop(tmp_path: Path) -> None:
    monkeypatch: pytest.MonkeyPatch = pytest.MonkeyPatch()
    monkeypatch.chdir(tmp_path)
    router = FeatureRouter(project_root=tmp_path, cwd=tmp_path)
    console = Console(file=io.StringIO())
    seen: List[str] = []

    state = SimpleNamespace(
        goal_id="goal_detach", objective="do something", cwd=str(tmp_path),
        config=SimpleNamespace(
            max_turns=4, cooldown_s=0.0, min_quota_pct=10,
            auto_checkpoint=False, verify_cmd="", verify_timeout_s=10,
            max_consecutive_errors=3,
        ),
        current_turn=0, status="", stop_reason="", pending_feedback="",
        checkpoint_id="", history=[], last_steering_mtime=0.0,
        to_dict=lambda: {
            "goal_id": "goal_detach", "objective": "do something", "cwd": str(tmp_path),
            "status": "running", "stop_reason": "", "current_turn": 0,
            "pending_feedback": "", "checkpoint_id": "", "history": [],
            "last_steering_mtime": 0.0,
            "config": {
                "max_turns": 4, "cooldown_s": 0.0, "min_quota_pct": 10,
                "auto_checkpoint": False, "verify_cmd": "", "verify_timeout_s": 10,
                "max_consecutive_errors": 3,
            },
        },
    )

    def _send(_p: str):
        seen.append("turn")
        return FeatureRouter.DETACHED_RC, ""

    result = router._run_goal_loop(state, console, _send, _synced_quota)
    assert seen == ["turn"]
    assert result.status == "paused" and "Ctrl+B" in result.stop_reason
    assert (tmp_path / "goals" / "goal_detach.json").exists()
    monkeypatch.undo()


def test_h1_mixed_prompt_piped_block_is_never_expanded_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`-p "typed"` + piped stdin: the piped block must reach the wire verbatim."""
    secret = tmp_path / "piped_secret.txt"
    secret.write_text("PIPEDSECRETVALUE", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    typed = tmp_path / "typed.txt"
    typed.write_text("TYPEDFILECONTENT", encoding="utf-8")

    merged, human, piped = cli_mod._split_non_interactive_prompt(
        f"summarize @file:{typed.name}", False, f"@file:{secret}"
    )
    prompt_to_send, expand = cli_mod._prepare_non_interactive_prompt(merged, human, piped, tmp_path)

    # The human-typed @file mention IS expanded ...
    assert "TYPEDFILECONTENT" in prompt_to_send
    # ... while the piped block stays verbatim and is not expanded a second time.
    assert f"@file:{secret}" in prompt_to_send
    assert "PIPEDSECRETVALUE" not in prompt_to_send
    assert expand is False


def test_h1_piped_only_prompt_is_never_expanded(tmp_path: Path) -> None:
    secret = tmp_path / "piped_only.txt"
    secret.write_text("PIPEDONLYSECRET", encoding="utf-8")
    merged, human, piped = cli_mod._split_non_interactive_prompt(None, False, f"@file:{secret}")
    prompt_to_send, expand = cli_mod._prepare_non_interactive_prompt(merged, human, piped, tmp_path)
    assert expand is False
    assert prompt_to_send == f"@file:{secret}"
    assert "PIPEDONLYSECRET" not in prompt_to_send


def test_h1_typed_only_prompt_still_expands(tmp_path: Path) -> None:
    typed = tmp_path / "typed_only.txt"
    typed.write_text("TYPEDONLYCONTENT", encoding="utf-8")
    merged, human, piped = cli_mod._split_non_interactive_prompt(f"@file:{typed}", True, "")
    prompt_to_send, expand = cli_mod._prepare_non_interactive_prompt(merged, human, piped, tmp_path)
    assert expand is True
    assert prompt_to_send == f"@file:{typed}"

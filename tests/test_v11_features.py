"""Comprehensive automated tests for Gemini Web Bridge CLI v1.1 modular features.

Covers real Git repo operations (@git, /checkpoint save/list/restore, /review),
@file mention expansion, GEMINI.md/AGENTS.md memory + /init, custom slash commands,
and /plan workflows.
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from rich.console import Console

from bridge.features import (
    FeatureRouter,
    build_review_prompt,
    create_checkpoint,
    discover_custom_commands,
    expand_prompt_mentions,
    init_project_memory,
    list_checkpoints,
    load_project_memory,
    restore_checkpoint,
)


def _git(cwd: Path, *args: str) -> None:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.returncode == 0


def _init_temp_git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "app.py").write_text("print('v1')\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "initial commit")
    return repo


# ---------------------------------------------------------------------------
# 1. @file: and @git context injection
# ---------------------------------------------------------------------------


def test_context_inject_files_spaces_binary_and_missing(tmp_path: Path) -> None:
    (tmp_path / "hello.py").write_text("def hi():\n    return 42\n", encoding="utf-8")
    spaced = tmp_path / "dir with space"
    spaced.mkdir()
    (spaced / "note.txt").write_text("important spec", encoding="utf-8")
    (tmp_path / "bin.dat").write_bytes(b"\x00\x01\x02\x03")

    res = expand_prompt_mentions(
        'Explain @file:hello.py and @file:"dir with space/note.txt" and @file:bin.dat and @file:missing.py',
        cwd=tmp_path,
    )
    assert len(res.injected_files) == 2
    assert "def hi():" in res.prompt
    assert "important spec" in res.prompt
    assert any("二进制" in w for w in res.warnings)
    assert any("未找到" in w for w in res.warnings)


def test_context_inject_git_diff(tmp_path: Path) -> None:
    repo = _init_temp_git_repo(tmp_path)
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")

    res = expand_prompt_mentions("Check @git please", cwd=repo)
    assert res.injected_git is True
    assert "print('v2')" in res.prompt
    assert "Unstaged Diff" in res.prompt


# ---------------------------------------------------------------------------
# 2. GEMINI.md / AGENTS.md memory & /init
# ---------------------------------------------------------------------------


def test_memory_init_and_priority(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text("pytest\n", encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("Agents rule", encoding="utf-8")

    mem1 = load_project_memory(tmp_path)
    assert mem1 is not None and mem1.path.name == "AGENTS.md"

    ok, path, _ = init_project_memory(tmp_path)
    assert ok is True and path.name == "GEMINI.md"
    assert "Python (requirements.txt)" in path.read_text(encoding="utf-8")

    # GEMINI.md takes priority over AGENTS.md
    mem2 = load_project_memory(tmp_path)
    assert mem2 is not None and mem2.path.name == "GEMINI.md"

    # Non-overwrite guard unless --force
    ok_again, _, _ = init_project_memory(tmp_path, force=False)
    assert ok_again is False
    ok_force, _, _ = init_project_memory(tmp_path, force=True)
    assert ok_force is True


# ---------------------------------------------------------------------------
# 3. Custom slash commands (.gemini-bridge/commands/*.md)
# ---------------------------------------------------------------------------


def test_custom_commands_discovery_and_arguments(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    cwd = tmp_path / "cwd"
    (proj / "commands").mkdir(parents=True)
    (cwd / ".gemini-bridge" / "commands").mkdir(parents=True)

    (proj / "commands" / "explain.md").write_text(
        "# Explain code clearly\nExplain this in detail: $ARGUMENTS",
        encoding="utf-8",
    )
    (cwd / ".gemini-bridge" / "commands" / "explain.md").write_text(
        "---\ndescription: CWD override explain\n---\nCWD Explain: $ARGUMENTS",
        encoding="utf-8",
    )
    (cwd / ".gemini-bridge" / "commands" / "help.md").write_text(
        "# Should be ignored because reserved\nNo-op",
        encoding="utf-8",
    )

    cmds = discover_custom_commands(cwd=cwd, project_root=proj, reserved=("/help",))
    assert "/explain" in cmds
    assert "/help" not in cmds
    assert cmds["/explain"].description == "CWD override explain"
    assert cmds["/explain"].render("bridge/cli.py") == "CWD Explain: bridge/cli.py"


# ---------------------------------------------------------------------------
# 4. /checkpoint (save, list, restore) & /review
# ---------------------------------------------------------------------------


def test_checkpoint_save_list_restore_and_review(tmp_path: Path) -> None:
    repo = _init_temp_git_repo(tmp_path)

    # Clean repo -> /review reports no tracked diffs
    ok_clean, msg_clean = build_review_prompt(repo)
    assert ok_clean is False and "没有未提交" in msg_clean

    # Edit tracked file -> save checkpoint -> corrupt file -> restore checkpoint
    (repo / "app.py").write_text("print('good-edit')\n", encoding="utf-8")
    ok_rev, rev_prompt = build_review_prompt(repo, focus="security")
    assert ok_rev is True and "good-edit" in rev_prompt and "security" in rev_prompt

    ok_cp, _, info = create_checkpoint(repo, note="before risky refactor")
    assert ok_cp is True and info is not None

    ok_ls, items, _ = list_checkpoints(repo)
    assert ok_ls is True and len(items) == 1 and items[0].checkpoint_id == info.checkpoint_id

    # Simulate bad edit
    (repo / "app.py").write_text("BROKEN CODE\n", encoding="utf-8")
    assert "BROKEN CODE" in (repo / "app.py").read_text(encoding="utf-8")

    # Restore snapshot
    ok_rst, _ = restore_checkpoint(repo, info.checkpoint_id)
    assert ok_rst is True
    assert (repo / "app.py").read_text(encoding="utf-8") == "print('good-edit')\n"


# ---------------------------------------------------------------------------
# 5. FeatureRouter integration (/plan -> /plan run, /memory first-turn only)
# ---------------------------------------------------------------------------


def test_feature_router_plan_and_memory_lifecycle(tmp_path: Path) -> None:
    (tmp_path / "GEMINI.md").write_text("Always write modular code.", encoding="utf-8")
    console = Console(record=True)
    router = FeatureRouter(project_root=tmp_path, cwd=tmp_path, reserved_commands=("/help",))

    # Memory injected only on first turn, then reset on /new
    p1 = router.preprocess_prompt("Hello", console)
    p2 = router.preprocess_prompt("Follow up", console)
    assert "Always write modular code." in p1
    assert "Always write modular code." not in p2
    router.preprocess_prompt("/new", console)
    p3 = router.preprocess_prompt("Fresh chat", console)
    assert "Always write modular code." in p3

    # /plan -> records plan -> /plan run returns execution prompt
    with httpx.Client(trust_env=False) as client:
        handled, exp = router.handle_command(
            "/plan Refactor auth module",
            console=console,
            client=client,
            base_url="http://127.0.0.1:18765",
            send_turn=lambda _: (0, "1. Split auth.py\n2. Add pytest"),
            fetch_state=lambda: {},
        )
        assert handled is True and exp is None
        assert router.plan_state.active is True
        assert "Split auth.py" in router.plan_state.last_plan

        handled2, exec_prompt = router.handle_command(
            "/plan run",
            console=console,
            client=client,
            base_url="http://127.0.0.1:18765",
            send_turn=lambda _: (0, "ok"),
            fetch_state=lambda: {},
        )
        assert handled2 is True
        assert exec_prompt is not None and "PLAN APPROVED" in exec_prompt
        assert router.plan_state.active is False

"""A misspelled slash command must not be sent to Gemini."""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from rich.console import Console

from bridge.features.router import FeatureRouter

RESERVED = ("/help", "/history", "/exit", "/plan", "/download", "/usage", "/new", "/sync")


def _router(tmp_path: Path) -> FeatureRouter:
    return FeatureRouter(project_root=tmp_path, cwd=tmp_path, reserved_commands=RESERVED)


def _run(tmp_path: Path, raw: str) -> tuple[bool, object, str]:
    console = Console(file=io.StringIO(), width=200)
    handled, prompt = _router(tmp_path).handle_command(
        raw,
        console,
        client=None,
        base_url="",
        send_turn=lambda _p: (0, ""),
        fetch_state=lambda: {},
    )
    return handled, prompt, console.file.getvalue()


@pytest.mark.parametrize("raw,expected", [
    ("/hisotry 2", "/history"),
    ("/exitt", "/exit"),
    ("/downlaod", "/download"),
])
def test_misspelled_command_is_not_sent_and_suggests_a_fix(tmp_path: Path, raw: str, expected: str) -> None:
    handled, prompt, out = _run(tmp_path, raw)
    assert handled is True, "a misspelled command must stop the turn"
    assert prompt is None, "nothing may be sent to the web UI"
    assert "未知命令" in out
    assert expected in out


def test_unknown_command_still_can_be_sent_when_prefixed_with_a_space(tmp_path: Path) -> None:
    handled, prompt, out = _run(tmp_path, " /hisotry 2 is just text")
    assert handled is False
    assert prompt is None
    assert "未知命令" not in out


def test_registered_server_command_passes_through(tmp_path: Path) -> None:
    handled, prompt, out = _run(tmp_path, "/history 2")
    assert handled is False, "server-side /history must still be handled downstream"
    assert prompt is None
    assert "未知命令" not in out


def test_path_like_first_token_is_not_treated_as_a_command(tmp_path: Path) -> None:
    handled, prompt, _out = _run(tmp_path, "/home/me/archive.zip please unzip")
    assert handled is False

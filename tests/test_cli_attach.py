"""CLI-native attachments.

The companion window used to have its own drop-zone and send box. That split
the upload path away from the CLI. Attachments now stay in the CLI: `/attach`,
a dropped path, then the next prompt. The server still does the actual upload
via the existing `@attach:` directive.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from rich.console import Console

from bridge.cli import (
    _handle_attach_command,
    compose_prompt_with_attachments,
    extract_path_tokens,
    line_is_only_attachments,
    parse_attach_command,
    resolve_attach_path,
)
from bridge.gemini_sse import parse_img_directives


def test_extract_path_tokens_keeps_quoted_spaces() -> None:
    assert extract_path_tokens(r'"C:\Users\a\my file.zip" /tmp/b.txt') == [
        r"C:\Users\a\my file.zip",
        "/tmp/b.txt",
    ]


def test_compose_prompt_puts_attach_directives_first() -> None:
    out = compose_prompt_with_attachments("请审核", ["/tmp/a.zip", "/tmp/b.txt"])
    assert out.splitlines() == [
        '@attach:"/tmp/a.zip"',
        '@attach:"/tmp/b.txt"',
        "请审核",
    ]


def test_compose_prompt_attachments_only() -> None:
    assert compose_prompt_with_attachments("", ["/tmp/a.zip"]) == '@attach:"/tmp/a.zip"'


def test_line_of_real_files_is_a_drop(tmp_path: Path) -> None:
    one = tmp_path / "one.zip"
    two = tmp_path / "two txt.md"
    one.write_bytes(b"a")
    two.write_text("b", encoding="utf-8")
    found = line_is_only_attachments(f'"{one}" "{two}"')
    assert found == [one, two]


def test_a_sentence_mentioning_a_file_is_not_a_drop(tmp_path: Path) -> None:
    one = tmp_path / "one.zip"
    one.write_bytes(b"a")
    assert line_is_only_attachments(f"请看一下 {one} 里的结构") is None


def test_slash_command_is_not_a_drop() -> None:
    assert line_is_only_attachments("/status") is None
    assert line_is_only_attachments("/attach clear") is None


def test_resolve_attach_path_reads_a_local_file(tmp_path: Path) -> None:
    sample = tmp_path / "pkg.zip"
    sample.write_bytes(b"PK")
    assert resolve_attach_path(f'"{sample}"') == sample
    assert resolve_attach_path(str(tmp_path / "missing.zip")) is None


def test_resolve_attach_path_normalizes_relative_path_to_absolute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sample = tmp_path / "hosts.yml"
    sample.write_text("github.com:\n  user: demo\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert resolve_attach_path("./hosts.yml") == sample


def test_parse_attach_command_tilde_path_with_inline_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hosts = tmp_path / ".config" / "gh" / "hosts.yml"
    hosts.parent.mkdir(parents=True)
    hosts.write_text("github.com:\n  user: demo\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))

    assert parse_attach_command("~/.config/gh/hosts.yml 帮我连接到github") == (
        [hosts],
        "帮我连接到github",
    )
    assert parse_attach_command('"~/.config/gh/hosts.yml" 帮我连接到github') == (
        [hosts],
        "帮我连接到github",
    )
    assert parse_attach_command("'~/.config/gh/hosts.yml' 帮我连接到github") == (
        [hosts],
        "帮我连接到github",
    )


def test_parse_attach_command_multiple_files_preserves_prompt_quotes(tmp_path: Path) -> None:
    one = tmp_path / "one file.txt"
    two = tmp_path / "two.yml"
    one.write_text("a", encoding="utf-8")
    two.write_text("b", encoding="utf-8")

    paths, prompt = parse_attach_command(f'"{one}" {two} 帮我对比 "这两份" 文件')
    assert paths == [one, two]
    assert prompt == '帮我对比 "这两份" 文件'


def test_parse_attach_command_path_only_returns_empty_prompt(tmp_path: Path) -> None:
    spaced = tmp_path / "my config.yml"
    spaced.write_text("k: v\n", encoding="utf-8")

    assert parse_attach_command(str(spaced)) == ([spaced], "")
    assert parse_attach_command(f'"{spaced}"') == ([spaced], "")


def test_parse_attach_command_unquoted_spaces_with_prompt(tmp_path: Path) -> None:
    spaced = tmp_path / "my config.yml"
    spaced.write_text("k: v\n", encoding="utf-8")

    assert parse_attach_command(f"{spaced} 帮我分析") == ([spaced], "帮我分析")


def test_parse_attach_command_posix_escaped_spaces(tmp_path: Path) -> None:
    spaced = tmp_path / "my config.yml"
    spaced.write_text("k: v\n", encoding="utf-8")
    escaped = str(spaced).replace(" ", r"\ ")

    assert parse_attach_command(f"{escaped} 帮我分析") == ([spaced], "帮我分析")
    assert line_is_only_attachments(escaped) == [spaced]


def test_parse_attach_command_multiline_prompt(tmp_path: Path) -> None:
    sample = tmp_path / "hosts.yml"
    sample.write_text("k: v\n", encoding="utf-8")

    assert parse_attach_command(f"{sample}\n第一行\n第二行") == (
        [sample],
        "第一行\n第二行",
    )


def test_parse_attach_command_missing_file_returns_empty_paths(tmp_path: Path) -> None:
    missing = tmp_path / "missing.yml"
    assert parse_attach_command(f"{missing} 帮我连接到github") == (
        [],
        f"{missing} 帮我连接到github",
    )


def test_attach_command_output_roundtrips_through_server_parser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hosts = tmp_path / ".config" / "gh" / "hosts.yml"
    hosts.parent.mkdir(parents=True)
    hosts.write_text("github.com:\n  user: demo\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))

    paths, prompt = parse_attach_command('"~/.config/gh/hosts.yml" 帮我连接到github')
    outgoing = compose_prompt_with_attachments(prompt, [str(p) for p in paths])
    cleaned, attachments, errors = parse_img_directives(outgoing)

    assert errors == []
    assert cleaned == "帮我连接到github"
    assert len(attachments) == 1
    assert attachments[0]["filename"] == "hosts.yml"
    assert attachments[0]["kind"] == "attachment"


def test_handle_attach_command_queues_when_no_prompt(tmp_path: Path) -> None:
    sample = tmp_path / "hosts.yml"
    sample.write_text("k: v\n", encoding="utf-8")
    queued: list[str] = []
    sent: list[str] = []
    console = Console(record=True, width=120)

    _handle_attach_command(str(sample), queued, console, sent.append)

    assert queued == [str(sample)]
    assert sent == []
    assert "已加入下一条消息" in console.export_text()


def test_handle_attach_command_sends_immediately_with_inline_prompt_and_merges_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prior = tmp_path / "prior.txt"
    prior.write_text("hello", encoding="utf-8")
    hosts = tmp_path / ".config" / "gh" / "hosts.yml"
    hosts.parent.mkdir(parents=True)
    hosts.write_text("github.com:\n  user: demo\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))

    queued = [str(prior)]
    sent: list[str] = []
    console = Console(record=True, width=120)

    _handle_attach_command(
        '"~/.config/gh/hosts.yml" 帮我连接到github',
        queued,
        console,
        sent.append,
    )

    assert queued == []
    assert sent == [
        f'@attach:"{prior}"\n@attach:"{hosts}"\n帮我连接到github',
    ]


def test_handle_attach_command_reports_missing_file_without_sending(tmp_path: Path) -> None:
    prior = tmp_path / "prior.txt"
    prior.write_text("hello", encoding="utf-8")
    queued = [str(prior)]
    sent: list[str] = []
    console = Console(record=True, width=120)

    _handle_attach_command(
        f"{tmp_path / 'missing.yml'} 帮我连接到github",
        queued,
        console,
        sent.append,
    )

    assert queued == [str(prior)]
    assert sent == []
    out = console.export_text()
    assert "找不到文件:" in out
    assert "missing.yml" in out

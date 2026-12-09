"""CLI-native attachments.

The companion window used to have its own drop-zone and send box. That split
the upload path away from the CLI. Attachments now stay in the CLI: `/attach`,
a dropped path, then the next prompt. The server still does the actual upload
via the existing `@attach:` directive.
"""

from __future__ import annotations

from pathlib import Path

from bridge.cli import (
    compose_prompt_with_attachments,
    extract_path_tokens,
    line_is_only_attachments,
    resolve_attach_path,
)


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

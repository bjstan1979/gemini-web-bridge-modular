"""Local context injection for @file:<path> and @git mentions.

Allows users to feed local source files or Git working-tree status/diff directly
into Gemini Web prompts even without configuring an MCP server.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from os.path import expanduser
from pathlib import Path
from typing import List, Tuple

_FILE_MENTION_RE = re.compile(
    r'@file:(?:"([^"]+)"|\'([^\']+)\'|((?:\\.|[^\s\\])+))',
    re.IGNORECASE,
)
_POSIX_SHELL_UNESCAPE_RE = re.compile(r'\\([ \t\'"()\[\]&;<>|*?$`!])')
_GIT_MENTION_RE = re.compile(r"(?<!\S)@git(?!\S)", re.IGNORECASE)

DEFAULT_MAX_FILE_BYTES = 64_000
DEFAULT_MAX_GIT_CHARS = 32_000
LOCAL_CONTEXT_SEPARATOR = "\n\n---\n[Local Context Attached by CLI]\n\n"


@dataclass
class MentionResult:
    prompt: str
    injected_files: List[str] = field(default_factory=list)
    injected_git: bool = False
    warnings: List[str] = field(default_factory=list)


def _is_probably_binary(raw: bytes) -> bool:
    sample = raw[:4096]
    return b"\x00" in sample


def _run_git(cwd: Path, args: List[str], timeout_s: int = 8) -> Tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        return proc.returncode, out if out else err
    except FileNotFoundError:
        return 127, "git executable not found on PATH"
    except Exception as exc:
        return 1, str(exc)


def collect_git_context(cwd: Path, max_chars: int = DEFAULT_MAX_GIT_CHARS) -> Tuple[bool, str]:
    """Return (ok, formatted_markdown_or_error) for current Git working tree."""
    rc, top = _run_git(cwd, ["rev-parse", "--show-toplevel"])
    if rc != 0:
        return False, f"Not inside a Git repository ({top})"

    rc_b, branch_out = _run_git(cwd, ["rev-parse", "--abbrev-ref", "HEAD"])
    branch = branch_out if (rc_b == 0 and branch_out) else "HEAD (unborn)"
    rc_s, status_out = _run_git(cwd, ["status", "-sb"])
    status = status_out if rc_s == 0 else ""
    rc_u, diff_u_out = _run_git(cwd, ["diff", "--no-color"])
    diff_unstaged = diff_u_out if rc_u == 0 else ""
    rc_c, diff_c_out = _run_git(cwd, ["diff", "--cached", "--no-color"])
    diff_staged = diff_c_out if rc_c == 0 else ""

    sections = [
        f"### Git Context (`{branch}`)",
        "```text\n" + (status or "(clean)") + "\n```",
    ]
    if diff_staged:
        sections.append("#### Staged Diff\n```diff\n" + diff_staged + "\n```")
    if diff_unstaged:
        sections.append("#### Unstaged Diff\n```diff\n" + diff_unstaged + "\n```")
    if not diff_staged and not diff_unstaged:
        sections.append("_Working tree has no tracked diffs._")

    body = "\n\n".join(sections)
    if len(body) > max_chars:
        truncated = body[:max_chars]
        if truncated.count("```") % 2 == 1:
            truncated += "\n```"
        body = truncated + f"\n\n... [truncated git context at {max_chars} chars]"
    return True, body


_SENSITIVE_FILE_NAMES = {"secrets.json", ".env", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa"}


def expand_prompt_mentions(
    prompt: str,
    cwd: Path,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_git_chars: int = DEFAULT_MAX_GIT_CHARS,
    *,
    restrict_to_cwd: bool = False,
) -> MentionResult:
    """Expand @file:<path> and @git tokens into structured context blocks."""
    result = MentionResult(prompt=prompt)
    blocks: List[str] = []
    seen_files: set[Path] = set()

    def _replace_file(match: re.Match[str]) -> str:
        quoted = match.group(1) or match.group(2)
        unquoted = match.group(3)
        raw_path = (quoted or unquoted or "").strip()
        if not raw_path:
            return match.group(0)
        expanded_path = expanduser(raw_path)
        if raw_path.startswith("~") and expanded_path == raw_path:
            result.warnings.append(f"@file 未找到文件: {raw_path}")
            return match.group(0)
        candidate = Path(expanded_path)
        resolved = candidate if candidate.is_absolute() else (cwd / candidate)
        try:
            resolved = resolved.resolve()
        except Exception:
            pass
        if (not resolved.exists() or not resolved.is_file()) and unquoted and "\\" in raw_path:
            unescaped = _POSIX_SHELL_UNESCAPE_RE.sub(r"\1", raw_path)
            alt_cand = Path(expanduser(unescaped))
            alt_res = alt_cand if alt_cand.is_absolute() else (cwd / alt_cand)
            try:
                alt_res = alt_res.resolve()
            except Exception:
                pass
            if alt_res.exists() and alt_res.is_file():
                resolved = alt_res
                raw_path = unescaped
        if not resolved.exists() or not resolved.is_file():
            from bridge import wsl_proc
            if wsl_proc.is_wsl():
                wsl_p = wsl_proc.windows_to_wsl_path(raw_path)
                if wsl_p:
                    alt_wsl = Path(wsl_p)
                    try:
                        alt_wsl = alt_wsl.resolve()
                    except Exception:
                        pass
                    if alt_wsl.exists() and alt_wsl.is_file():
                        resolved = alt_wsl
        if not resolved.exists() or not resolved.is_file():
            result.warnings.append(f"@file 未找到文件: {raw_path}")
            return match.group(0)
        low_name = resolved.name.lower()
        if low_name in _SENSITIVE_FILE_NAMES or low_name.startswith(".env."):
            result.warnings.append(f"@file 拒绝读取敏感文件: {raw_path}")
            return match.group(0)
        if restrict_to_cwd:
            try:
                if not resolved.is_relative_to(cwd.resolve()):
                    result.warnings.append(f"@file 拒绝读取工作区外文件: {raw_path}")
                    return match.group(0)
            except Exception:
                result.warnings.append(f"@file 拒绝读取工作区外文件: {raw_path}")
                return match.group(0)
        if resolved in seen_files:
            return f"`{raw_path}`"
        seen_files.add(resolved)
        try:
            # 仅读取上限 + 1 字节，避免大文件被完整读入内存
            with resolved.open("rb") as fh:
                data = fh.read(max_file_bytes + 1)
        except Exception as exc:
            result.warnings.append(f"@file 读取失败 ({raw_path}): {exc}")
            return match.group(0)
        if _is_probably_binary(data):
            result.warnings.append(f"@file 跳过二进制文件: {raw_path}")
            return match.group(0)

        truncated = False
        if len(data) > max_file_bytes:
            data = data[:max_file_bytes]
            truncated = True
        text = data.decode("utf-8", errors="replace")
        lang = resolved.suffix.lstrip(".").lower()
        note = f"\n... [truncated at {max_file_bytes} bytes]" if truncated else ""
        try:
            rel = str(resolved.relative_to(cwd.resolve()))
        except Exception:
            rel = str(resolved)
        blocks.append(f"### File: `{rel}`\n```{lang}\n{text}{note}\n```")
        result.injected_files.append(rel)
        return f"`{rel}`"

    cleaned = _FILE_MENTION_RE.sub(_replace_file, prompt)

    if _GIT_MENTION_RE.search(cleaned):
        ok, git_block = collect_git_context(cwd, max_chars=max_git_chars)
        if ok:
            blocks.append(git_block)
            result.injected_git = True
            cleaned = _GIT_MENTION_RE.sub("the attached Git status & diff", cleaned)
        else:
            result.warnings.append(f"@git 跳过: {git_block}")

    if blocks:
        context_blob = "\n\n".join(blocks)
        result.prompt = f"{cleaned.strip()}{LOCAL_CONTEXT_SEPARATOR}{context_blob}"
    else:
        result.prompt = cleaned
    return result

"""Git-based safety checkpoints (/checkpoint) and uncommitted diff review (/review).

Checkpoints are stored in `.git/refs/gemini-bridge/checkpoints/<id>` via
`git stash create` + `git update-ref` so they never pollute the user's normal
`git stash list` or commit history.
"""

from __future__ import annotations

import json
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple

from .context_inject import collect_git_context

CHECKPOINT_REF_PREFIX = "refs/gemini-bridge/checkpoints"


@dataclass
class CheckpointInfo:
    checkpoint_id: str
    commit_hash: str
    created_at: str
    note: str
    branch: str


def _git(cwd: Path, args: List[str], timeout_s: int = 12) -> Tuple[int, str, str]:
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
        return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()
    except FileNotFoundError:
        return 127, "", "git executable not found"
    except Exception as exc:
        return 1, "", str(exc)


def _repo_root(cwd: Path) -> Optional[Path]:
    rc, out, _ = _git(cwd, ["rev-parse", "--show-toplevel"])
    if rc != 0 or not out:
        return None
    return Path(out)


def _meta_path(repo_root: Path) -> Path:
    # `.git` is a file in linked worktrees; resolve the real git dir.
    rc, out, _ = _git(repo_root, ["rev-parse", "--git-dir"])
    git_dir = Path(out).expanduser() if rc == 0 and out else repo_root / ".git"
    if not git_dir.is_absolute():
        git_dir = (repo_root / git_dir).resolve()
    return git_dir / "gemini-bridge-checkpoints.json"


def _load_meta(repo_root: Path) -> List[dict]:
    p = _meta_path(repo_root)
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_meta(repo_root: Path, items: List[dict]) -> None:
    p = _meta_path(repo_root)
    p.write_text(json.dumps(items, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def create_checkpoint(cwd: Path, note: str = "") -> Tuple[bool, str, Optional[CheckpointInfo]]:
    """Create a non-destructive Git snapshot of current tracked working-tree state."""
    root = _repo_root(cwd)
    if root is None:
        return False, "当前目录不是 Git 仓库，无法创建 /checkpoint 快照。", None

    rc_head, head_sha, err_head = _git(root, ["rev-parse", "HEAD"])
    if rc_head != 0 or not head_sha:
        return False, f"Git 仓库尚无初始提交，无法创建快照: {err_head}", None

    _, branch, _ = _git(root, ["rev-parse", "--abbrev-ref", "HEAD"])
    # `git stash create` takes no message argument; a note starting with `-`
    # would be parsed as a flag. Keep the note in our metadata file instead.
    rc_stash, stash_sha, _ = _git(root, ["stash", "create"])
    snap_sha = stash_sha if (rc_stash == 0 and stash_sha) else head_sha

    ts = time.strftime("%Y%m%d_%H%M%S")
    existing = _load_meta(root)
    max_seq = 0
    for it in existing:
        cid_prev = str(it.get("checkpoint_id") or "")
        parts = cid_prev.rsplit("_", 1)
        if len(parts) == 2 and parts[1].isdigit():
            max_seq = max(max_seq, int(parts[1]))
    seq = max(len(existing), max_seq) + 1
    cp_id = f"cp_{ts}_{seq:02d}"

    rc_ref, _, err_ref = _git(root, ["update-ref", f"{CHECKPOINT_REF_PREFIX}/{cp_id}", snap_sha])
    if rc_ref != 0:
        return False, f"保存快照引用失败: {err_ref}", None

    info = CheckpointInfo(
        checkpoint_id=cp_id,
        commit_hash=snap_sha,
        created_at=time.strftime("%Y-%m-%d %H:%M:%S"),
        note=note or ("clean HEAD snapshot" if snap_sha == head_sha else "working tree snapshot"),
        branch=branch or "HEAD",
    )
    existing.append(
        {
            "checkpoint_id": info.checkpoint_id,
            "commit_hash": info.commit_hash,
            "created_at": info.created_at,
            "note": info.note,
            "branch": info.branch,
            "is_stash": snap_sha != head_sha,
        }
    )
    _save_meta(root, existing[-50:])
    return True, f"已创建快照 `{info.checkpoint_id}` ({info.commit_hash[:8]})", info


def list_checkpoints(cwd: Path) -> Tuple[bool, List[CheckpointInfo], str]:
    """List saved checkpoints in newest-first order."""
    root = _repo_root(cwd)
    if root is None:
        return False, [], "当前目录不是 Git 仓库。"
    raw = _load_meta(root)
    items = [
        CheckpointInfo(
            checkpoint_id=str(x.get("checkpoint_id", "")),
            commit_hash=str(x.get("commit_hash", "")),
            created_at=str(x.get("created_at", "")),
            note=str(x.get("note", "")),
            branch=str(x.get("branch", "")),
        )
        for x in reversed(raw)
        if x.get("checkpoint_id")
    ]
    return True, items, ""


def restore_checkpoint(cwd: Path, checkpoint_id: str) -> Tuple[bool, str]:
    """Restore tracked files to the state captured in checkpoint_id."""
    root = _repo_root(cwd)
    if root is None:
        return False, "当前目录不是 Git 仓库，无法回滚。"

    needle = (checkpoint_id or "").strip()
    if not needle:
        return False, "请指定要回滚的快照 ID。"

    items = _load_meta(root)
    target = None
    for item in reversed(items):
        if str(item.get("checkpoint_id", "")) == needle:
            target = item
            break
    if target is None:
        suffix_matches = [
            item for item in reversed(items)
            if str(item.get("checkpoint_id", "")).endswith(needle)
        ]
        if len(suffix_matches) == 1:
            target = suffix_matches[0]
        elif len(suffix_matches) > 1:
            return False, f"快照后缀 `{checkpoint_id}` 匹配到多个快照，请使用完整快照 ID。"
    if target is None:
        return False, f"未找到快照 `{checkpoint_id}`，请先用 `/checkpoint list` 查看。"

    sha = str(target["commit_hash"])
    is_stash = bool(target.get("is_stash"))
    if not sha:
        return False, f"快照 `{target['checkpoint_id']}` 缺少 commit hash，无法回滚。"

    # Clean-tree checkpoints record HEAD directly; dirty-tree checkpoints record a
    # `git stash create` merge commit whose first parent (<sha>^1) is the original HEAD.
    reset_target = f"{sha}^1" if is_stash else sha
    rc_rst, _, err_rst = _git(root, ["reset", "--hard", reset_target])
    if rc_rst != 0:
        return False, f"重置工作区失败: {err_rst}"

    if is_stash:
        rc_app, _, err_app = _git(root, ["stash", "apply", "--index", sha])
        if rc_app != 0:
            # Fallback without --index if index conflicts
            rc_app2, _, err_app2 = _git(root, ["stash", "apply", sha])
            if rc_app2 != 0:
                return False, f"恢复快照差异失败: {err_app2 or err_app}"

    return True, f"已回滚到快照 `{target['checkpoint_id']}` ({sha[:8]})"


def build_review_prompt(cwd: Path, focus: str = "") -> Tuple[bool, str]:
    """Build a structured code-review prompt from current uncommitted Git diff."""
    ok, git_ctx = collect_git_context(cwd)
    if not ok:
        return False, git_ctx
    if "no tracked diffs" in git_ctx:
        return False, "当前工作区没有未提交的跟踪文件改动，无需 /review。"

    focus_line = f"\n重点审查方向: {focus.strip()}\n" if focus.strip() else ""
    prompt = (
        "请对下面当前 Git 工作区的未提交改动做一次严谨的代码审查（只分析与给建议，不要直接修改文件）：\n"
        "1. **严重缺陷 / Bug / 回归风险**（标出具体文件名和问题点）\n"
        "2. **边界条件、错误处理与安全隐患**\n"
        "3. **可维护性与测试覆盖建议**\n"
        "4. **最终结论**：可提交 / 建议修改后再提交\n"
        f"{focus_line}\n---\n{git_ctx}"
    )
    return True, prompt

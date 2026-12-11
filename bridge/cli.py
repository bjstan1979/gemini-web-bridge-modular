"""Standalone open-source modern TUI CLI for Gemini Web Local Bridge.

Inspired by Antigravity (agy) CLI aesthetics — 100% open-source Python (rich + prompt_toolkit),
zero dependency on external agy.exe or ~/.gemini/.

Features:
  - Rainbow emblem header + active profile & workspace path
  - Live streaming Markdown rendering with syntax-highlighted code blocks & animated spinner
  - Interactive '/' slash-command autocomplete dropdown with descriptions
  - Sticky bottom status bar showing real-time Gemini Web state:
      ● 网页桥 | 网页余 XX% · 周余 YY% | 上下文 X轮/Y% | Neon·Medium · Chat
  - Persistent command history + clean non-interactive '-p' print mode
"""

from __future__ import annotations

import argparse
import atexit
import codecs
import ctypes
import html
import io
import json
import math
import os
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, Iterable, Optional, Tuple

import httpx
from pygments import highlight as pygments_highlight
from pygments.formatters import TerminalTrueColorFormatter
from pygments.lexers import TextLexer, get_lexer_by_name
from prompt_toolkit import PromptSession
from prompt_toolkit.application import run_in_terminal
from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.formatted_text import HTML
from prompt_toolkit.history import FileHistory
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.styles import Style as PTStyle
from rich import box
from rich.cells import cell_len, get_character_cell_size
from rich.console import Console, Group
from rich.markup import escape as rich_escape
from rich.live import Live
from rich.markdown import Markdown
from rich.panel import Panel
from rich.rule import Rule
from rich.spinner import Spinner
from rich.table import Table
from rich.text import Text

PROJECT_ROOT = Path(os.environ.get("GEMINI_BRIDGE_ROOT", Path(__file__).resolve().parent.parent)).resolve()
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from bridge import turn_errors as _turn_errors
from bridge.features import (
    APP_VERSION,
    FeatureRouter,
    MIN_EXTENSION_VERSION,
    V11_SLASH_COMMANDS,
    expand_prompt_mentions,
    is_extension_outdated,
    read_cached_update_status,
    start_background_update_check,
)
from bridge.features.router import UnexpandedPrompt
from bridge.sdk import safe_local_target
from bridge.tui_tasks import TuiTaskManager, TuiTaskSession, TurnJob
from bridge.tui_workspace import (
    load_workspace_state,
    save_workspace_state,
    workspace_state_path,
)

CONFIG_PATH = PROJECT_ROOT / "config.json"
SECRETS_PATH = PROJECT_ROOT / "secrets.json"
HISTORY_PATH = PROJECT_ROOT / "logs" / ".cli_history"

if os.name == "nt":
    os.system("")

CLI_VERSION = APP_VERSION

# Turn-level failure codes the bridge embeds in the answer text as
# ``**Gemini Web Error (`<code>`):** ...``. These are real failures, not answers: treat them as
# non-zero exits so headless/scripted callers can stop instead of re-sending prompts into an
# account Google is already limiting.
_detect_turn_error_code = _turn_errors.detect_turn_error_code
_TRANSIENT_TURN_ERROR_CODES = _turn_errors.TRANSIENT_TURN_ERROR_CODES


SLASH_COMMANDS: list[Tuple[str, str]] = [
    *V11_SLASH_COMMANDS,
    ("/history", "列出或切换历史会话 (/history 查看列表，/history 2 切到第2条)"),
    ("/progress", "实时查看 Gemini 网页端对话进度与生成状态 (/progress [序号|ID|URL|关键词] [--full])"),
    ("/sync", "从 Gemini 网页端严格 1:1 同步并还原当前会话的全部状态与输出"),
    ("/download", "下载当前 Gemini 对话生成的文件 (/download 最新 · list 列表 · all 全部 · <序号/文件名> · --to <目录>)"),
    ("/browser", "显示或隐藏后台 Gemini 网页窗口"),
    ("/ui", "唤起伴生小窗控制面板 (账号/额度/媒体/网页显隐)"),
    ("/trace", "查看完整思考轨迹浮层 (Ctrl+T，支持←/→翻轮) · 切换显示 (F2)"),
    ("/mode task", "切换为 Task 自主任务模式"),
    ("/mode chat", "切换为 Chat 默认对话模式"),
    ("/think", "查看或切换思考深度 (/think low | medium | high)"),
    ("/model", "列出或切换网页端模型 (如 /model Auto, /model Everyday help)"),
    ("/usage", "同步官方 Gemini Web 配额 (Usage limits) 与本地账本"),
    ("/new", "新建对话（若当前会话在后台运行中，自动新开并发会话）"),
    ("/tasks", "查看/切换并行任务会话 (/tasks 列表 · /task <编号> 切换 · /task new 新开 · /task close <编号>)"),
    ("/switch", "切换到指定并行任务会话 (同 /task <编号>)"),
    ("/bg", "在新会话后台并行执行任务，不阻塞当前输入 (/bg <问题>)"),
    ("/handoff", "总结压缩当前会话 -> 存盘 handoffs/ -> 自动开新对话续接"),
    ("/resume", "切换到指定历史会话 (同 /history，如 /resume 1 或关键词)"),
    ("/web", "使用原生 Google Search 并保留引用链接"),
    ("/raw", "仅本轮跳过附加指令前缀"),
    ("/attach", "附加本地文件 (/attach 路径 [问题] | clear；也可直接把文件拖进终端)"),
    ("/status", "查看桥接、模型、思考深度、配额与 Always Allow 状态"),
    ("/slots", "查看或关闭并发后台窗口槽位 (/slots · /slots close slot_1)"),
    ("/clear", "清屏并重绘顶部标题"),
    ("/help", "显示全部快捷键与命令帮助"),
    ("/exit", "退出 CLI 并自动关闭桥接与后台浏览器进程"),
]


class SlashCompleter(Completer):
    def __init__(self, extra_provider=None) -> None:
        self._extra_provider = extra_provider

    def get_completions(self, document, complete_event) -> Iterable[Completion]:
        text = document.text_before_cursor.lstrip()
        if not text.startswith("/"):
            return
        low = text.lower()
        entries = list(SLASH_COMMANDS)
        if callable(self._extra_provider):
            try:
                entries.extend(self._extra_provider())
            except Exception:
                pass
        for cmd, desc in entries:
            if cmd.lower().startswith(low):
                yield Completion(
                    cmd,
                    start_position=-len(text),
                    display=cmd,
                    display_meta=desc,
                )


def load_connection() -> Tuple[str, str]:
    host, port = "127.0.0.1", 18765
    if CONFIG_PATH.exists():
        try:
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
            host = str(cfg.get("host") or host)
            port = int(cfg.get("port") or port)
        except Exception:
            pass
    token = ""
    if SECRETS_PATH.exists():
        try:
            sec = json.loads(SECRETS_PATH.read_text(encoding="utf-8-sig"))
            token = str(sec.get("bridge_token") or "")
        except Exception:
            pass
    return f"http://{host}:{port}", token


def fetch_state(client: httpx.Client, base_url: str) -> Optional[Dict[str, Any]]:
    try:
        r = client.get(f"{base_url}/api/state", timeout=1.2)
        if r.status_code == 200:
            return r.json()
    except Exception:
        pass
    return None


def _render_emblem_lines() -> list[Text]:
    """Render a crisp 16x12 half-block colorful crossed Hammer & Sickle emblem (6 terminal rows)."""
    # S=Sickle gold (continuous smooth crescent), H=Hammer head crimson, h=Hammer shaft coral-orange, X=Crossing bright gold
    bitmap = [
        ".....SSSSSS.....",
        "...SSS....SSS...",
        "....HHH.....SS..",
        "...HHHHH....SS..",
        "..HHHH......SS..",
        "...HH.hh....SS..",
        ".......hh..SS...",
        "....SS..XXSS....",
        "...SSSSSXXh.....",
        "..SS..SS..hh....",
        ".SS........hh...",
        "............h...",
    ]
    palette = {
        "S": "#facc15",  # bright gold sickle
        "H": "#ef4444",  # vivid crimson hammer head
        "h": "#fb923c",  # warm orange-red hammer shaft
        "X": "#fde047",  # glowing gold intersection
    }
    rows: list[Text] = []
    for y in range(0, len(bitmap), 2):
        top = bitmap[y]
        bot = bitmap[y + 1]
        t = Text()
        for ch_t, ch_b in zip(top, bot):
            ct = palette.get(ch_t)
            cb = palette.get(ch_b)
            if ct and cb:
                if ct == cb:
                    t.append("█", style=ct)
                else:
                    t.append("▀", style=f"{ct} on {cb}")
            elif ct:
                t.append("▀", style=ct)
            elif cb:
                t.append("▄", style=cb)
            else:
                t.append(" ")
        rows.append(t)
    return rows


def _format_display_cwd(max_cols: int = 52) -> str:
    """Return a compact display path with `~` for home directory."""
    cwd_str = str(Path.cwd())
    try:
        home_str = str(Path.home())
        if cwd_str == home_str:
            cwd_str = "~"
        elif cwd_str.startswith(home_str + os.sep):
            cwd_str = "~" + cwd_str[len(home_str) :]
    except Exception:
        pass
    return _truncate_for_cols(cwd_str, max_cols)


def print_banner(console: Console, base_url: str, st: Optional[Dict[str, Any]]) -> None:
    ext = (st or {}).get("extension") or {}
    ok = bool((st or {}).get("ok"))
    connected = bool((st or {}).get("extension_connected"))
    model = ext.get("active_model") or "Gemini Web"
    think = f" · {ext['thinking_level']}" if ext.get("thinking_level") else ""
    default_mode = str(((st or {}).get("config") or {}).get("gemini_mode") or "task").title()
    sess_turns = int(((st or {}).get("session") or {}).get("turn_count") or 0)
    mode = default_mode if (sess_turns == 0 and default_mode == "Task") else (ext.get("chat_mode") or default_mode)
    profile = (st or {}).get("active_profile") or "default"
    chat_label, _ = _format_hud_chat_label(st, max_cols=30)

    if not ok:
        status_pill = ("● 离线", "bold #f87171")
    elif not connected:
        status_pill = ("● 扩展未连", "bold #fbbf24")
    else:
        status_pill = ("● 已连接", "bold #34d399")

    cols = getattr(console, "width", None) or shutil.get_terminal_size((100, 30)).columns
    compact = cols < 76

    line1 = Text.assemble(
        ("Gemini Web Bridge ", "bold #60a5fa"),
        (f"v{CLI_VERSION}  ", "#64748b"),
        status_pill,
    )
    line2 = Text.assemble(
        ("✦ ", "bold #a78bfa"),
        (f"{model}{think}", "bold #e2e8f0"),
        ("  ·  ", "#475569"),
        (f"{mode}", "bold #38bdf8"),
        ("  ·  ", "#475569"),
        (f"profile: {profile}", "#94a3b8"),
    )
    line3_parts: list[Tuple[str, str]] = []
    if chat_label:
        line3_parts.extend([("对话 ", "#64748b"), (chat_label, "#7dd3fc"), ("  ·  ", "#475569")])
    line3_parts.append((base_url, "#64748b"))
    line3 = Text.assemble(*line3_parts)
    line4 = Text.assemble(("⌂ ", "#475569"), (_format_display_cwd(max(24, cols - (28 if not compact else 10))), "#94a3b8"))
    line5 = Text("")
    line6 = Text.assemble(
        ("/", "bold #7dd3fc"), (" 菜单  ", "#64748b"),
        ("?", "bold #7dd3fc"), (" 指南  ", "#64748b"),
        ("Ctrl+T", "bold #fbbf24"), (" 轨迹  ", "#64748b"),
        ("F2", "bold #fbbf24"), (" 隐藏  ", "#64748b"),
        ("Ctrl+B", "bold #fbbf24"), (" 后台  ", "#64748b"),
        ("Enter", "bold #94a3b8"), (" 发送", "#64748b"),
    )

    meta_block = Group(line1, line2, line3, line4, line5, line6)
    if compact:
        body: Any = meta_block
    else:
        grid = Table.grid(padding=(0, 2))
        grid.add_column(no_wrap=True)
        grid.add_column()
        grid.add_row(Group(*_render_emblem_lines()), meta_block)
        body = grid

    console.print()
    console.print(Panel(body, box=box.ROUNDED, border_style="#334155", padding=(0, 2), expand=False))

    cfg = (st or {}).get("config") if isinstance((st or {}).get("config"), dict) else None
    cached_upd = read_cached_update_status(PROJECT_ROOT, current_version=CLI_VERSION, config=cfg)
    if cached_upd and cached_upd.has_update and cached_upd.latest_version:
        console.print(
            f"  [bold #34d399]▎ ✦ 发现新版本 v{cached_upd.latest_version}[/] "
            f"[#94a3b8]（当前 v{CLI_VERSION}）· 输入 [/][bold #60a5fa]/update[/][#94a3b8] 安全升级[/]"
        )
    if connected and is_extension_outdated(ext.get("version"), MIN_EXTENSION_VERSION):
        console.print(
            f"  [bold #fbbf24]▎ ⚠ 浏览器扩展版本 ({ext.get('version')}) 低于要求 (v{MIN_EXTENSION_VERSION})[/]"
            "[#94a3b8] · 输入 [/][bold #60a5fa]/reload[/][#94a3b8] 一键热重载扩展（或在 edge://extensions 点刷新）[/]"
        )
    console.print()


def print_help(console: Console) -> None:
    quick_tips = Text.assemble(
        ("1. ", "bold #60a5fa"), ("首次启动输入 ", "#cbd5e1"), ("/browser", "bold #7dd3fc"), (" 唤出网页 → 登录 Google 并在扩展页加载 ", "#cbd5e1"), ("extension/", "bold #7dd3fc"), (" → 再输 ", "#cbd5e1"), ("/browser", "bold #7dd3fc"), (" 隐藏\n", "#cbd5e1"),
        ("2. ", "bold #60a5fa"), ("直接对话、Task 自主模式、", "#cbd5e1"), ("/web", "bold #7dd3fc"), (" 联网、", "#cbd5e1"), ("@img:", "bold #7dd3fc"), (" 传图（支持拖拽路径）、", "#cbd5e1"), ("/history", "bold #7dd3fc"), (" 切历史\n", "#cbd5e1"),
        ("3. ", "bold #60a5fa"), ("(可选) 输入 ", "#cbd5e1"), ("/ui", "bold #7dd3fc"), (" 绑定网页端 MCP（推荐 ", "#cbd5e1"), ("local-shell-mcp", "bold #a78bfa"), ("），让 Gemini 操作本机文件与终端\n", "#cbd5e1"),
        ("4. ", "bold #60a5fa"), ("快捷键：", "#cbd5e1"),
        ("Ctrl+T", "bold #fbbf24"), (" 思考轨迹（←/→ 翻轮） · ", "#94a3b8"),
        ("F2/Ctrl+O", "bold #fbbf24"), (" 隐藏轨迹 · ", "#94a3b8"),
        ("Ctrl+B", "bold #fbbf24"), (" 切后台 · ", "#94a3b8"),
        ("Ctrl+C", "bold #fbbf24"), (" 中断 · ", "#94a3b8"),
        ("Shift+Enter/Ctrl+J", "bold #fbbf24"), (" 换行", "#94a3b8"),
    )
    console.print(
        Panel(
            quick_tips,
            title="[bold #60a5fa]✦ 快速上手 / Quick Start[/]",
            box=box.ROUNDED,
            border_style="#334155",
            padding=(0, 2),
        )
    )

    groups: list[Tuple[str, set[str]]] = [
        ("对话与模型", {"/model", "/think", "/mode task", "/mode chat", "/web", "/raw", "/plan", "/review"}),
        ("会话与并行任务", {"/new", "/tasks", "/switch", "/bg", "/history", "/resume", "/sync", "/progress", "/handoff", "/slots"}),
        ("文件与上下文", {"/attach", "/download", "/memory", "/checkpoint", "/commands"}),
        ("窗口与系统", {"/status", "/usage", "/trace", "/browser", "/ui", "/reload", "/update", "/clear", "/help", "/exit"}),
    ]
    used: set[str] = set()

    tbl = Table(
        box=box.SIMPLE_HEAD,
        border_style="#334155",
        header_style="bold #7dd3fc",
        padding=(0, 1),
        show_edge=False,
    )
    tbl.add_column("指令", style="bold #60a5fa", no_wrap=True)
    tbl.add_column("说明", style="#e2e8f0")

    for idx, (gname, keys) in enumerate(groups):
        if idx > 0:
            tbl.add_row("", "")
        tbl.add_row(f"[bold #a78bfa]▍ {gname}[/]", "")
        for cmd, desc in SLASH_COMMANDS:
            if cmd in keys and cmd not in used:
                tbl.add_row(f"  {cmd}", desc)
                used.add(cmd)
        if gname == "文件与上下文":
            tbl.add_row("  @file:<path>", "注入本地源码文件上下文（含空格请加引号）")
            tbl.add_row("  @git", "注入当前仓库 git status + git diff 上下文")
            tbl.add_row("  @img:<path>", "附加本地图片（支持直接拖入终端）")
            tbl.add_row("  @attach:<path>", "附加任意本地文件（如 @attach:\"./a.zip\" 请审核）")

    leftovers = [(c, d) for c, d in SLASH_COMMANDS if c not in used]
    if leftovers:
        tbl.add_row("", "")
        tbl.add_row("[bold #a78bfa]▍ 其他指令[/]", "")
        for cmd, desc in leftovers:
            tbl.add_row(f"  {cmd}", desc)

    console.print(tbl)


def _format_hud_chat_label(st: Optional[Dict[str, Any]], *, max_cols: int = 24) -> Tuple[str, bool]:
    """Return `(label, is_new_chat)` for the CLI HUD (`新对话` for a new chat, or title)."""
    if not st or not st.get("ok"):
        return "", False
    ext = st.get("extension") or {}
    if not st.get("extension_connected") and not ext:
        return "", False

    url = str(ext.get("url") or "").strip()
    conv_id = str(ext.get("conversation_id") or "").strip()
    if not conv_id and url:
        m = re.search(r"/app/([a-zA-Z0-9_-]{6,})", url)
        if m:
            conv_id = m.group(1)

    raw_title_clean = re.sub(
        r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\_-])",
        "",
        str(ext.get("conversation_title") or ""),
    )
    raw_title_clean = re.sub(r"[\x00-\x1f\x7f]", " ", raw_title_clean)
    raw_title = " ".join(raw_title_clean.split())
    low_title = raw_title.lower()
    sess_turns = int(((st.get("session") or {}).get("turn_count")) or 0)
    generic_new_titles = {"", "new chat", "untitled", "untitled chat", "新对话", "发起新对话"}

    explicit_new = ext.get("is_new_chat")
    if explicit_new is True or (not conv_id and low_title in generic_new_titles and (sess_turns == 0 or not url or url.rstrip("/").endswith("/app"))):
        return "新对话", True

    if raw_title and low_title not in generic_new_titles:
        return _truncate_for_cols(raw_title, max_cols), False
    if conv_id:
        return _truncate_for_cols(f"对话 {conv_id[:8]}", max_cols), False
    return "新对话", True


def _hud_chat_budget() -> int:
    cols, _ = shutil.get_terminal_size((100, 30))
    return max(14, min(28, cols - 68))


def build_bottom_toolbar(
    state_cache: Dict[str, Any],
    client: httpx.Client,
    base_url: str,
    *,
    task_badge: str = "",
) -> HTML:
    now = time.monotonic()
    if now - state_cache.get("ts", 0.0) >= 1.5:
        state_cache["data"] = fetch_state(client, base_url)
        state_cache["ts"] = now

    st = state_cache.get("data")
    if not st or not st.get("ok"):
        from bridge import wsl_proc
        if wsl_proc.is_wsl():
            hint = "./scripts/wsl/launch-all.sh"
        elif sys.platform == "darwin":
            hint = "./scripts/mac/launch-all.sh"
        else:
            hint = "一键启动-Gemini网页CLI"
        return HTML(f" <style fg='#f87171'><b>● 网页桥离线</b></style> <style fg='#94a3b8'>(请运行 {hint})</style> ")

    ext = st.get("extension") or {}
    connected = bool(st.get("extension_connected"))
    sess = st.get("session") or {}
    off = (st.get("usage") or {}).get("official") or {}

    chunks = []
    if not connected:
        chunks.append("<style fg='#f87171'><b>● 扩展未连</b></style>")
    elif sess.get("busy"):
        chunks.append("<style fg='#fbbf24'><b>● 生成中</b></style>")
    else:
        chunks.append("<style fg='#34d399'><b>● 网页桥</b></style>")

    cur_pct = off.get("currentPct")
    wk_pct = off.get("weeklyPct")
    if isinstance(cur_pct, (int, float)):
        cur_rem = max(0, int(100 - cur_pct))
        c_col = "#f87171" if cur_rem <= 15 else ("#fbbf24" if cur_rem <= 40 else "#34d399")
        q = f"<style fg='{c_col}'>网页余 <b>{cur_rem}%</b></style>"
        if isinstance(wk_pct, (int, float)):
            wk_rem = max(0, int(100 - wk_pct))
            w_col = "#f87171" if wk_rem <= 15 else ("#fbbf24" if wk_rem <= 40 else "#34d399")
            q += f" <style fg='#475569'>·</style> <style fg='{w_col}'>周余 {wk_rem}%</style>"
        chunks.append(q)
    else:
        chunks.append("<style fg='#94a3b8'>配额 /usage</style>")

    turns = int(sess.get("turn_count") or 0)
    if turns:
        chunks.append(f"<style fg='#60a5fa'>{turns} 轮</style>")

    chat_label, chat_is_new = _format_hud_chat_label(st, max_cols=_hud_chat_budget())
    if chat_label:
        safe_chat = html.escape(chat_label, quote=False)
        if chat_is_new:
            chunks.append(f"<style fg='#38bdf8'><b>{safe_chat}</b></style>")
        else:
            chunks.append(f"<style fg='#38bdf8'>对话 <b>{safe_chat}</b></style>")

    model = html.escape(str(ext.get("active_model") or "Web"), quote=False)
    think = html.escape(f"·{ext['thinking_level']}", quote=False) if ext.get("thinking_level") else ""
    default_mode = str(((st or {}).get("config") or {}).get("gemini_mode") or "task").title()
    mode = html.escape(str(ext.get("chat_mode") or default_mode), quote=False)
    chunks.append(f"<style fg='#a78bfa'><b>{model}{think}</b></style> <style fg='#475569'>·</style> <style fg='#cbd5e1'>{mode}</style>")

    if task_badge:
        safe_badge = html.escape(task_badge, quote=False)
        chunks.append(f"<style fg='#38bdf8'><b>{safe_badge}</b></style>")

    sep = " <style fg='#334155'>│</style> "
    return HTML(" " + sep.join(chunks) + "  <style fg='#64748b'>/help</style> ")


def _parse_download_cli_command(raw: str) -> Optional[Tuple[str, Optional[str], bool]]:
    """Parse `/download [target] [--to <dir> | -o <path>]`.

    Returns None if `raw` is not a `/download` command with `--to` / `-o`.
    Otherwise returns `(target_str, dest_str, as_file)`.
    """
    stripped = (raw or "").strip()
    if not re.match(r"^/(?:download|dl|downloads)(?:\s|$)", stripped, re.IGNORECASE):
        return None
    # Preserve Windows backslashes (e.g. --to C:\Users\me\out) even on WSL/Linux.
    use_posix = (os.name != "nt") and not bool(re.search(r"[A-Za-z]:\\", stripped))
    try:
        tokens = shlex.split(stripped, posix=use_posix)
    except ValueError:
        tokens = stripped.split()
    if not tokens:
        return None

    target_parts: list[str] = []
    dest: Optional[str] = None
    as_file = False
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok in ("--to", "-o", "--out") and i + 1 < len(tokens):
            dest = tokens[i + 1].strip("\"'")
            as_file = tok in ("-o", "--out")
            i += 2
            continue
        if tok.startswith("--to="):
            dest = tok.split("=", 1)[1].strip("\"'")
            as_file = False
            i += 1
            continue
        if tok.startswith("--out="):
            dest = tok.split("=", 1)[1].strip("\"'")
            as_file = True
            i += 1
            continue
        target_parts.append(tok)
        i += 1

    if dest is None:
        return None
    return " ".join(target_parts).strip() or "latest", dest, as_file


def _parse_progress_cli_command(raw: str) -> Optional[Tuple[str, bool]]:
    """Parse `/progress | /live | /peek [target] [--full]` -> `(target, full)` or None."""
    stripped = (raw or "").strip()
    if not re.match(r"^/(?:progress|live|peek)(?:\s|$)", stripped, re.IGNORECASE):
        return None
    try:
        tokens = shlex.split(stripped)
    except ValueError:
        tokens = stripped.split()
    full = False
    target_parts: list[str] = []
    for tok in tokens[1:]:
        if tok in {"--full", "-f"}:
            full = True
        else:
            target_parts.append(tok)
    return " ".join(target_parts).strip(), full


def _fetch_progress_report(
    client: httpx.Client,
    base_url: str,
    target: str = "",
    *,
    full: bool = False,
    exact: bool = False,
    include_turns: bool = False,
    open_if_closed: bool = True,
    session_key: Optional[str] = None,
    timeout_s: float = 35.0,
) -> Tuple[bool, Dict[str, Any]]:
    """Query Bridge `/api/progress` without touching `turn_lock`."""
    params: Dict[str, str] = {"target": target, "full": "1" if full else "0"}
    if exact:
        params["exact"] = "1"
    if include_turns:
        params["include_turns"] = "1"
    if not open_if_closed:
        params["open_if_closed"] = "0"
    if session_key is not None:
        params["session"] = session_key
    r = client.get(
        f"{base_url}/api/progress",
        params=params,
        timeout=timeout_s,
    )
    data = r.json() if r.content else {}
    if r.status_code != 200:
        err = str(data.get("detail") or data.get("error") or f"HTTP {r.status_code}")
        return False, {"ok": False, "phase": "error", "error": err, "markdown": f"Progress check failed: `{err}`"}
    return bool(data.get("ok")), data


def _emit_progress_plain(
    client: httpx.Client,
    base_url: str,
    target: str = "",
    *,
    full: bool = False,
    json_output: bool = False,
) -> int:
    """Handle non-interactive `/progress` or `--progress` output."""
    try:
        ok, data = _fetch_progress_report(client, base_url, target, full=full)
    except Exception as exc:
        ok = False
        data = {
            "ok": False,
            "phase": "error",
            "error": str(exc),
            "markdown": "",
        }
    md = str(data.get("markdown") or "")
    thought_preview = str(((data.get("content") or {}).get("thought_preview")) or "")
    if json_output:
        out = dict(data)
        out.setdefault("answer", md)
        out.setdefault("thoughts", thought_preview)
        print(json.dumps(out, ensure_ascii=False))
    elif md:
        print(md)
    else:
        print(f"Progress check failed: {data.get('error') or 'Unknown error'}", file=sys.stderr)
    return 0 if ok else 1


def _download_files_to_dest(
    client: httpx.Client,
    base_url: str,
    target: str,
    dest_str: str,
    *,
    as_file: bool = False,
) -> Tuple[bool, str, list[Dict[str, Any]]]:
    """Trigger bridge download and copy/write saved files to a local CLI destination."""
    r = client.post(
        f"{base_url}/api/files/download",
        json={"target": target or "latest"},
        timeout=95.0,
    )
    try:
        data = r.json() if r.content else {}
    except ValueError:
        data = {}
    if r.status_code != 200 or not data.get("ok"):
        err = str(data.get("detail") or data.get("error") or f"HTTP {r.status_code}")
        return False, err, []

    files = data.get("files") or []
    resolved_dest_str = dest_str
    if os.name != "nt" and re.match(r"^[A-Za-z]:[\\/]", resolved_dest_str):
        try:
            from bridge import wsl_proc
            if wsl_proc.is_wsl():
                converted = wsl_proc.windows_to_wsl_path(resolved_dest_str)
                if converted:
                    resolved_dest_str = converted
        except Exception:
            pass
    dest = Path(resolved_dest_str).expanduser()
    if not dest.is_absolute():
        dest = (Path.cwd() / dest).resolve()

    saved_paths: list[str] = []
    single_file_target = as_file and len(files) == 1 and not (dest.exists() and dest.is_dir())
    if not single_file_target:
        dest.mkdir(parents=True, exist_ok=True)
    else:
        dest.parent.mkdir(parents=True, exist_ok=True)

    for rec in files:
        http_url = str(rec.get("http_url") or "")
        raw_fname = str(rec.get("filename") or "gemini_file")
        out_path = dest.resolve() if single_file_target else safe_local_target(dest, raw_fname)
        if http_url:
            from bridge.sdk import _same_origin
            if http_url.startswith(("http://", "https://")):
                target_url = http_url
                if not _same_origin(target_url, base_url):
                    with httpx.Client(trust_env=False, timeout=60.0) as anon:
                        fr = anon.get(target_url)
                else:
                    fr = client.get(target_url, timeout=60.0)
            else:
                rel = http_url if http_url.startswith("/") else f"/{http_url}"
                fr = client.get(f"{base_url}{rel}", timeout=60.0)
            fr.raise_for_status()
            out_path.write_bytes(fr.content)
        else:
            # Local fallback is restricted to the bridge media directory.
            media_root = (PROJECT_ROOT / "media").resolve()
            src_path = Path(str(rec.get("path") or "")).expanduser().resolve()
            if not src_path.is_relative_to(media_root) or not src_path.is_file():
                continue
            out_path.write_bytes(src_path.read_bytes())
        saved_paths.append(str(out_path))

    lines = [f"已下载 {len(saved_paths)} 个文件到目标路径："]
    for p in saved_paths:
        lines.append(f"- `{p}`")
    if saved_paths:
        # A separate block keeps the paths easy to read and copy out of the chat panel.
        lines.append("")
        lines.append("**本地路径**")
        for p in saved_paths:
            lines.append(f"- {p}")
    if data.get("errors"):
        lines.append("\n部分失败：" + "; ".join(str(e) for e in data["errors"]))
    return True, "\n".join(lines), files


def _is_removed_goal_command(text: str) -> bool:
    """True when the text is the removed /goal command, not a prompt that merely mentions it."""
    first = (text or "").strip().splitlines()[0].strip() if text else ""
    head = first.split(None, 1)[0].lower() if first else ""
    return head == "/goal"


def _fetch_headless_session_meta(
    client: httpx.Client,
    base_url: str,
    session_key: str = "",
) -> Dict[str, str]:
    meta = {
        "session_key": session_key,
        "conversation_id": "",
        "conversation_url": "",
        "conversation_title": "",
    }
    try:
        resp = client.get(f"{base_url}/api/state", timeout=2.0)
        if resp.status_code != 200:
            return meta
        st = resp.json()
        if not isinstance(st, dict):
            return meta
        if session_key:
            slots = ((st.get("slots") or {}).get("slots") or []) if isinstance(st.get("slots"), dict) else []
            for s in slots:
                if isinstance(s, dict) and str(s.get("session_key") or "") == session_key:
                    meta["conversation_id"] = str(s.get("conversation_id") or "")
                    meta["conversation_url"] = str(s.get("url") or "")
                    meta["conversation_title"] = str(s.get("conversation_title") or "")
                    return meta
        ext = st.get("extension") or {}
        if isinstance(ext, dict):
            meta["conversation_id"] = str(ext.get("conversation_id") or "")
            meta["conversation_url"] = str(ext.get("url") or "")
            meta["conversation_title"] = str(ext.get("conversation_title") or "")
    except Exception:
        pass
    return meta


def stream_plain(
    client: httpx.Client,
    base_url: str,
    token: str,
    prompt: str,
    *,
    json_output: bool = False,
    timeout_s: Optional[float] = None,
    expand_mentions: bool = True,
    resume_target: Optional[str] = None,
    session_key: str = "",
) -> int:
    """Plain stdout streaming (or structured --json) for non-interactive -p mode."""
    prog_cmd = _parse_progress_cli_command(prompt)
    if prog_cmd is not None:
        target, full_flag = prog_cmd
        return _emit_progress_plain(client, base_url, target, full=full_flag, json_output=json_output)

    dl_dest = _parse_download_cli_command(prompt)
    if dl_dest is not None:
        target, dest_str, as_file = dl_dest
        try:
            ok, msg, files = _download_files_to_dest(client, base_url, target, dest_str, as_file=as_file)
        except Exception as exc:
            ok, msg, files = False, str(exc), []
        if json_output:
            print(
                json.dumps(
                    {"ok": ok, "answer": msg if ok else "", "error": "" if ok else msg, "files": files},
                    ensure_ascii=False,
                )
            )
        elif ok:
            print(msg)
        else:
            print(f"Download failed: {msg}", file=sys.stderr)
        return 0 if ok else 1

    expanded = expand_prompt_mentions(prompt, Path.cwd()) if expand_mentions else SimpleNamespace(prompt=prompt)
    url = f"{base_url}/v1beta/models/gemini-web:streamGenerateContent?alt=sse"
    headers = {"x-goog-api-key": token, "Content-Type": "application/json"}
    eff_timeout: Optional[float] = float(timeout_s) if (timeout_s is not None and float(timeout_s) > 0) else None
    if eff_timeout is not None:
        headers["X-Bridge-Timeout"] = f"{eff_timeout:g}"
    clean_resume = str(resume_target or "").strip()
    if clean_resume:
        headers["X-Bridge-Resume"] = clean_resume
    payload = {"contents": [{"role": "user", "parts": [{"text": expanded.prompt}]}]}
    answer_chunks: list[str] = []
    thought_chunks: list[str] = []
    wall_deadline: Optional[float] = (time.monotonic() + eff_timeout) if eff_timeout is not None else None
    req_timeout: Any = (
        httpx.Timeout(
            connect=min(10.0, max(1.0, eff_timeout)),
            # No 25s cap: before SSE headers arrive there are no keepalives,
            # so a long legitimate pre-header wait must not time out early.
            read=max(0.05, eff_timeout),
            write=min(30.0, max(5.0, eff_timeout)),
            pool=10.0,
        )
        if eff_timeout is not None
        else None
    )
    transient_errors = (
        httpx.ConnectError,
        httpx.RemoteProtocolError,
        httpx.ReadError,
        httpx.WriteError,
        httpx.ConnectTimeout,
    )
    retry_delays = (0.6, 1.5)

    def _emit_timeout(err_msg: str) -> int:
        # Best-effort stop scoped to this client's X-Bridge-Session so the slot is released cleanly.
        try:
            client.post(f"{base_url}/api/turn/stop", timeout=3.0)
        except Exception:
            pass
        if json_output:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "timeout": True,
                        "timeout_s": eff_timeout,
                        "error": err_msg,
                        "answer": "".join(answer_chunks),
                        "thoughts": "".join(thought_chunks),
                    },
                    ensure_ascii=False,
                )
            )
        else:
            print(f"\nRequest timed out: {err_msg}", file=sys.stderr)
        return 124

    try:
        for attempt in range(len(retry_delays) + 1):
            headers_received = False
            try:
                with client.stream("POST", url, headers=headers, json=payload, timeout=req_timeout) as resp:
                    headers_received = True
                    if resp.status_code != 200:
                        err_txt = resp.read().decode("utf-8", errors="replace")
                        if json_output:
                            print(json.dumps({"ok": False, "status": resp.status_code, "error": err_txt}, ensure_ascii=False))
                        else:
                            print(f"HTTP {resp.status_code}: {err_txt}", file=sys.stderr)
                        return 1
                    for line in resp.iter_lines():
                        if wall_deadline is not None and time.monotonic() >= wall_deadline:
                            raise TimeoutError(f"Request timed out after {eff_timeout:g}s")
                        if not line or not line.startswith("data:"):
                            continue
                        try:
                            frame = json.loads(line[5:].lstrip())
                        except Exception:
                            continue
                        for cand in frame.get("candidates") or []:
                            for part in (cand.get("content") or {}).get("parts") or []:
                                txt = part.get("text")
                                if not txt:
                                    continue
                                if part.get("thought"):
                                    thought_chunks.append(txt)
                                else:
                                    answer_chunks.append(txt)
                                    if not json_output:
                                        sys.stdout.write(txt)
                                        sys.stdout.flush()
                break
            except (httpx.ReadTimeout, httpx.PoolTimeout, TimeoutError) as exc:
                return _emit_timeout(f"Request timed out after {eff_timeout:g}s" if eff_timeout is not None else str(exc))
            except transient_errors as exc:
                if wall_deadline is not None and time.monotonic() >= wall_deadline:
                    return _emit_timeout(f"Request timed out after {eff_timeout:g}s")
                # Only retry before the server accepts the request; retrying after HTTP 200 could duplicate a turn.
                if not headers_received and not answer_chunks and not thought_chunks and attempt < len(retry_delays):
                    time.sleep(retry_delays[attempt])
                    continue
                if isinstance(exc, httpx.ConnectTimeout):
                    return _emit_timeout(f"Connection timed out after {eff_timeout:g}s" if eff_timeout is not None else str(exc))
                raise
        full_answer = "".join(answer_chunks)
        full_thoughts = "".join(thought_chunks)
        if "**Gemini Web Error (`timeout`):**" in full_answer:
            err_line = full_answer.split("**Gemini Web Error (`timeout`):**", 1)[-1].strip()
            if json_output:
                print(
                    json.dumps(
                        {
                            "ok": False,
                            "timeout": True,
                            "timeout_s": eff_timeout,
                            "error": err_line or "Gemini Web turn timed out",
                            "answer": full_answer,
                            "thoughts": full_thoughts,
                        },
                        ensure_ascii=False,
                    )
                )
            else:
                print()
            return 124
        # A turn-level failure (quota_limit / captcha / throttle / upstream_error) is delivered by
        # the bridge as a normal text chunk, so without this check it looked like a successful
        # answer with rc=0, so any caller looping turns kept re-sending prompts straight into an
        # account that was already being limited.
        turn_err_code = _detect_turn_error_code(full_answer)
        if turn_err_code:
            if json_output:
                print(
                    json.dumps(
                        {
                            "ok": False,
                            "error": f"Gemini Web Error ({turn_err_code})",
                            "code": turn_err_code,
                            "retryable": turn_err_code in _TRANSIENT_TURN_ERROR_CODES,
                            "answer": full_answer,
                            "thoughts": full_thoughts,
                        },
                        ensure_ascii=False,
                    )
                )
            else:
                print()
            return 1
        if full_answer.lstrip().startswith("**Failed to resume conversation"):
            if json_output:
                print(
                    json.dumps(
                        {
                            "ok": False,
                            "code": "resume_failed",
                            "error": full_answer.strip(),
                            "answer": full_answer,
                            "thoughts": full_thoughts,
                        },
                        ensure_ascii=False,
                    )
                )
            else:
                print()
            return 1
        if json_output:
            sess_meta = _fetch_headless_session_meta(client, base_url, session_key=session_key)
            print(
                json.dumps(
                    {
                        "ok": True,
                        "answer": full_answer,
                        "thoughts": full_thoughts,
                        **sess_meta,
                    },
                    ensure_ascii=False,
                )
            )
        else:
            print()
        return 0
    except KeyboardInterrupt:
        try:
            client.post(f"{base_url}/api/turn/stop", timeout=3.0)
        except Exception:
            pass
        return 130
    except Exception as exc:
        if json_output:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"Bridge connection error: {exc}", file=sys.stderr)
        return 1


def _code_box_width() -> int:
    cols = shutil.get_terminal_size((100, 30)).columns
    return max(36, min(cols - 2, 88))


def _code_block_header(lang: str) -> str:
    label = lang or "code"
    width = _code_box_width()
    bar = "─" * max(6, width - len(label) - 4)
    return f"\033[38;2;51;65;85m╭─ \033[1;38;2;125;211;252m{label}\033[0m\033[38;2;51;65;85m {bar}\033[0m"


def _code_block_footer() -> str:
    width = _code_box_width()
    return "\033[38;2;51;65;85m╰" + "─" * max(20, width - 1) + "\033[0m"


def _highlight_code_line(code_line: str, lang: str) -> str:
    """Syntax-highlight a single code line in One-Dark true-color style."""
    try:
        lexer = get_lexer_by_name(lang, stripnl=False) if lang else TextLexer(stripnl=False)
    except Exception:
        lexer = TextLexer(stripnl=False)
    formatter = TerminalTrueColorFormatter(style="one-dark")
    highlighted = pygments_highlight(code_line, lexer, formatter).rstrip("\r\n")
    return f"\033[38;2;51;65;85m│\033[0m  {highlighted}\033[0m\n"


def _short_url_host(url: str) -> str:
    m = re.match(r"^https?://(?:www\.)?([^/]+)", url, re.IGNORECASE)
    return m.group(1) if m else ""


def _apply_inline_styles(text: str, base_ans: str) -> str:
    """Style inline Markdown tokens while keeping inline-code spans protected."""
    code_tokens: list[str] = []

    def _stash_code(m: re.Match[str]) -> str:
        idx = len(code_tokens)
        code_tokens.append(f"\033[38;2;125;211;252;48;2;30;41;59m {m.group(1)} \033[0m{base_ans}")
        return f"\x00CODE{idx}\x00"

    out = re.sub(r"`([^`]+)`", _stash_code, text)

    def _fmt_link(m: re.Match[str]) -> str:
        label, url = m.group(1), m.group(2)
        host = _short_url_host(url)
        host_hint = f"\033[38;2;100;116;139m ({host})\033[0m" if host and host.lower() not in label.lower() else ""
        return f"\033]8;;{url}\033\\\033[4;38;2;96;165;250m{label}\033[0m\033]8;;\033\\{host_hint}{base_ans}"

    out = re.sub(r"(?<!\x1b)\[([^\]]+)\]\((https?://[^)]+)\)", _fmt_link, out)
    out = re.sub(
        r"\*\*([^*]+)\*\*",
        lambda m: f"\033[1;38;2;248;250;252m{m.group(1)}\033[0m{base_ans}",
        out,
    )
    out = re.sub(
        r"~~([^~]+)~~",
        lambda m: f"\033[9;38;2;100;116;139m{m.group(1)}\033[0m{base_ans}",
        out,
    )
    out = re.sub(
        r"(?<!\*)\*(?!\s)([^*\n]+?)(?<!\s)\*(?!\*)",
        lambda m: f"\033[3;38;2;203;213;225m{m.group(1)}\033[0m{base_ans}",
        out,
    )

    for idx, styled_code in enumerate(code_tokens):
        out = out.replace(f"\x00CODE{idx}\x00", styled_code)
    return out


def _style_inline_markdown(line: str) -> str:
    """Apply clean modern Markdown styling (headings, rules, quotes, lists, inline tokens)."""
    RESET = "\033[0m"
    ANS = "\033[38;2;226;232;240m"

    stripped = line.strip()
    if stripped and re.match(r"^(?:[-*_]\s*){3,}$", stripped):
        rule_w = max(24, min(shutil.get_terminal_size((100, 30)).columns - 4, 72))
        return f"\033[38;2;51;65;85m{'─' * rule_w}{RESET}"

    hm = re.match(r"^(#{1,6})\s+(.*)$", line)
    if hm:
        lvl = len(hm.group(1))
        title = _apply_inline_styles(hm.group(2), "")
        if lvl == 1:
            return f"\033[1;38;2;96;165;250m▍ {title}{RESET}"
        if lvl == 2:
            return f"\033[1;38;2;125;211;252m{title}{RESET}"
        return f"\033[1;38;2;167;139;250m{title}{RESET}"

    qm = re.match(r"^(\s*)>\s?(.*)$", line)
    if qm:
        quote_ans = "\033[3;38;2;148;163;184m"
        q_body = _apply_inline_styles(qm.group(2), quote_ans)
        return f"{qm.group(1)}\033[38;2;71;85;105m┃\033[0m {quote_ans}{q_body}{RESET}"

    tm = re.match(r"^(\s*)[-*]\s+\[([ xX])\]\s+(.*)$", line)
    if tm:
        checked = tm.group(2).lower() == "x"
        box_tok = "\033[38;2;52;211;153m☑\033[0m" if checked else "\033[38;2;100;116;139m☐\033[0m"
        body = _apply_inline_styles(tm.group(3), ANS)
        return f"{tm.group(1)}{box_tok} {ANS}{body}{RESET}"

    bm = re.match(r"^(\s*)([-*])\s+(.*)$", line)
    if bm:
        indent = bm.group(1)
        depth = len(indent) // 2
        bullet = "•" if depth == 0 else ("◦" if depth == 1 else "▪")
        b_col = "\033[38;2;96;165;250m" if depth == 0 else "\033[38;2;56;189;248m"
        body = _apply_inline_styles(bm.group(3), ANS)
        return f"{indent}{b_col}{bullet}\033[0m {ANS}{body}{RESET}"

    om = re.match(r"^(\s*)(\d+\.)\s+(.*)$", line)
    if om:
        body = _apply_inline_styles(om.group(3), ANS)
        return f"{om.group(1)}\033[1;38;2;96;165;250m{om.group(2)}\033[0m {ANS}{body}{RESET}"

    return f"{ANS}{_apply_inline_styles(line, ANS)}{RESET}"


_INLINE_CELL_TOKEN_RE = re.compile(
    r"\[([^\]]+)\]\((https?://[^)]+)\)"
    r"|`([^`]+)`"
    r"|\*\*([^*]+)\*\*"
    r"|\*([^*]+)\*"
    r"|<br\s*/?>"
)
_TABLE_SEP_CELL_RE = re.compile(r"^\s*:?-{2,}:?\s*$")


def _is_table_candidate_line(line: str) -> bool:
    s = line.strip()
    return bool(s and "|" in s)


def _split_table_row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith(r"\|"):
        s = s[:-1]
    return [cell.strip().replace(r"\|", "|") for cell in re.split(r"(?<!\\)\|", s)]


def _is_table_separator_line(line: str) -> bool:
    s = line.strip()
    if not s or "|" not in s:
        return False
    has_outer_pipes = s.startswith("|") or s.endswith("|")
    cells = _split_table_row(s)
    if not cells or (not has_outer_pipes and len(cells) < 2):
        return False
    return all(bool(_TABLE_SEP_CELL_RE.match(c)) for c in cells)


def _parse_table_alignments(sep_line: str) -> list[str]:
    aligns: list[str] = []
    for c in _split_table_row(sep_line):
        t = c.strip()
        if t.startswith(":") and t.endswith(":"):
            aligns.append("center")
        elif t.endswith(":"):
            aligns.append("right")
        else:
            aligns.append("left")
    return aligns


def _inline_md_to_rich_text(cell: str, *, base_style: str = "#e2e8f0") -> Text:
    """Convert inline Markdown inside a table cell to Rich Text for exact CJK/ANSI wrapping."""
    txt = Text()
    pos = 0
    for m in _INLINE_CELL_TOKEN_RE.finditer(cell):
        if m.start() > pos:
            txt.append(cell[pos : m.start()], style=base_style)
        if m.group(1) is not None and m.group(2) is not None:
            # Clickable OSC 8 link (keeps columns narrow & aligned without dumping raw URLs)
            txt.append(m.group(1), style=f"underline #60a5fa link {m.group(2)}")
        elif m.group(3) is not None:
            txt.append(f" {m.group(3)} ", style="#7dd3fc on #1e293b")
        elif m.group(4) is not None:
            txt.append(m.group(4), style="bold #f8fafc")
        elif m.group(5) is not None:
            txt.append(m.group(5), style=f"italic {base_style}")
        else:
            txt.append("\n")
        pos = m.end()
    if pos < len(cell):
        txt.append(cell[pos:], style=base_style)
    return txt


def _render_markdown_table_ansi(table_lines: list[str], *, width: Optional[int] = None) -> list[str]:
    """Render a GFM Markdown table into width-aware, CJK-aligned true-color ANSI lines via Rich."""
    if len(table_lines) < 2 or not _is_table_separator_line(table_lines[1]):
        return [_style_inline_markdown(ln) for ln in table_lines]

    headers = _split_table_row(table_lines[0])
    aligns = _parse_table_alignments(table_lines[1])
    body_rows = [_split_table_row(ln) for ln in table_lines[2:] if ln.strip()]
    col_count = len(headers) if headers else max([len(aligns)] + [len(r) for r in body_rows], default=0)
    if col_count <= 0:
        return [_style_inline_markdown(ln) for ln in table_lines]

    while len(headers) < col_count:
        headers.append("")
    while len(aligns) < col_count:
        aligns.append("left")

    # Normalize each body row to exactly col_count columns (merge overflow into last column)
    norm_rows: list[list[str]] = []
    for row in body_rows:
        if len(row) > col_count:
            extra = " ".join(c for c in row[col_count - 1 :] if c)
            norm_rows.append(row[: col_count - 1] + [extra])
        else:
            norm_rows.append(row + [""] * (col_count - len(row)))
    body_rows = norm_rows

    term_w = width if width is not None else max(48, shutil.get_terminal_size((100, 24)).columns - 1)
    # Estimate natural column display widths so wide description columns get proportional room
    col_widths = [max(4, cell_len(_inline_md_to_rich_text(headers[i]).plain)) for i in range(col_count)]
    for row in body_rows:
        for i in range(min(col_count, len(row))):
            w = cell_len(_inline_md_to_rich_text(row[i]).plain)
            if w > col_widths[i]:
                col_widths[i] = w
    # Overhead: 1 left border + col_count * (2 padding + 1 right border)
    natural_total = sum(col_widths) + col_count * 3 + 1
    needs_wrap = natural_total > term_w

    tbl = Table(
        box=box.HORIZONTALS,
        border_style="#334155",
        header_style="bold #7dd3fc",
        show_lines=True,
        padding=(0, 1),
        expand=needs_wrap,
    )
    for idx in range(col_count):
        # Smooth sub-linear ratio so long text columns get more room without crushing short columns
        ratio = max(1, min(4, int((col_widths[idx] ** 0.5) / 2.2))) if needs_wrap else None
        tbl.add_column(
            _inline_md_to_rich_text(headers[idx], base_style="bold #7dd3fc"),
            justify=aligns[idx],  # type: ignore[arg-type]
            overflow="fold",
            ratio=ratio,
        )
    for row in body_rows:
        padded = row[:col_count] + [""] * max(0, col_count - len(row))
        tbl.add_row(*[_inline_md_to_rich_text(cell) for cell in padded])

    buf = io.StringIO()
    temp_console = Console(
        file=buf,
        force_terminal=True,
        color_system="truecolor",
        width=term_w,
        legacy_windows=False,
    )
    temp_console.print(tbl)
    return buf.getvalue().splitlines()


def _typewriter_ansi(text: str) -> None:
    """Emit styled ANSI string smoothly character-by-character without breaking ANSI escape codes."""
    if not text:
        return
    # Tokenize into ANSI escape sequences and visible characters
    tokens = re.findall(r"\033\[[0-9;]*m|.", text, flags=re.DOTALL)
    vis_count = sum(1 for t in tokens if not t.startswith("\033["))
    delay = min(0.008, 0.14 / max(1, vis_count)) if vis_count > 1 else 0.0
    for tok in tokens:
        sys.stdout.write(tok)
        if not tok.startswith("\033["):
            sys.stdout.flush()
            if delay > 0.0005:
                time.sleep(delay)
    sys.stdout.flush()



_THOUGHT_STEP_VERB_RE = re.compile(
    r"(?<=[a-z])(?=(?:"
    r"Running|Scanning|Scaning|Inspecting|Tracing|Auditing|Reviewing|Investigating|"
    r"Fixing|Checking|Reading|Writing|Searching|Analyzing|Testing|Verifying|Updating|"
    r"Editing|Creating|Building|Compiling|Executing|Loading|Parsing|Fetching|Validating|"
    r"Resolving|Debugging|Refactoring|Deploying|Pushing|Committing|Planning|Drafting|"
    r"Formatting|Cleaning|Locating|Confirming|Evaluating|Comparing|Extracting|Exploring|"
    r"Mapping|Summarizing|Applying|Patching|Reloading"
    r")\b)"
)
_THOUGHT_NOISE_LINE_RE = re.compile(
    r"^(?:thinking(?:\s+it\s+through)?[….]*|finished\s+thinking|show\s+thinking|hide\s+thinking|"
    r"gemini\s*(?:said|说)|思考过程|已完成思考|正在思考)$",
    re.IGNORECASE,
)


def format_thought_steps(raw: str) -> list[str]:
    """Split and format raw/concatenated Gemini Web thinking & tool trajectory text into clean steps."""
    text = str(raw or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return []
    text = re.sub(
        r"^(?:Thinking(?:\s+it\s+through)?[….]*|Finished\s+thinking|Show\s+thinking|Hide\s+thinking)\s*",
        "",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"\s*(?:Gemini\s*(?:said|说))\s*$", "", text, flags=re.IGNORECASE)
    text = re.sub(r"([a-z0-9\u4e00-\u9fff.])(Gembridge)(?=[A-Z\u4e00-\u9fff]|$)", r"\1\n⚙ Gembridge · ", text)
    text = re.sub(r"(^|\n)(Gembridge)([A-Z\u4e00-\u9fff])", r"\1⚙ Gembridge · \3", text)
    text = re.sub(r"(^|\n)\[Gembridge\]\s*", r"\1⚙ Gembridge · ", text)
    text = _THOUGHT_STEP_VERB_RE.sub("\n", text)

    steps: list[str] = []
    seen: set[str] = set()
    for raw_ln in text.splitlines():
        ln = re.sub(r"\s+", " ", raw_ln).strip()
        ln = re.sub(r"^⚙\s*Gembridge\s*·\s*$", "", ln).strip()
        ln = re.sub(r"\s*(?:Gembridge\s*)?(?:Gemini\s*(?:said|说))\s*$", "", ln, flags=re.IGNORECASE).strip()
        if not ln or _THOUGHT_NOISE_LINE_RE.match(ln):
            continue
        if ln not in seen:
            seen.add(ln)
            steps.append(ln)
    return steps


class _StreamRenderer:
    """Stateful streaming renderer: agy-style dimmed rolling single-line thinking + Markdown + One-Dark code blocks."""

    def __init__(self, *, expand_thoughts: bool = False) -> None:
        self.expand_thoughts = expand_thoughts
        self.in_thought = False
        self.thought_line_start = True
        self.thought_buf = ""
        self.thought_steps: list[str] = []
        self.thought_started_at: Optional[float] = None
        self.thought_elapsed_s: int = 0
        self.in_code = False
        self.code_lang = ""
        self.line_buf = ""
        self.table_buf: list[str] = []
        self.in_table = False

    def record_thought(self, delta: str) -> str:
        """Record incoming thought delta and return the latest deduplicated single-line step preview."""
        if self.thought_started_at is None:
            self.thought_started_at = time.monotonic()
        self.thought_buf += delta
        self.thought_steps = format_thought_steps(self.thought_buf)
        return self.thought_steps[-1] if self.thought_steps else ""

    def emit_thought_expanded(self, delta: str) -> None:
        DIM_BAR = "\033[38;2;71;85;105m│ \033[0m"
        DIM_ITALIC = "\033[3;38;2;148;163;184m"
        RESET = "\033[0m"
        GEMINI_STAR = "\033[1;38;2;66;133;244m✦\033[0m"
        if not self.in_thought:
            sys.stdout.write(f"{GEMINI_STAR} \033[1;38;2;148;163;184mThinking\033[0m\n")
            sys.stdout.flush()
            self.in_thought = True
            self.thought_line_start = True
        formatted_steps = format_thought_steps(delta)
        rendered_delta = ("\n".join(f"• {s}" for s in formatted_steps) + "\n") if formatted_steps else ""
        if not rendered_delta:
            return
        for ch in rendered_delta:
            if self.thought_line_start:
                sys.stdout.write(DIM_BAR + DIM_ITALIC)
                self.thought_line_start = False
            sys.stdout.write(ch)
            sys.stdout.flush()
            if ch == "\n":
                sys.stdout.write(RESET)
                self.thought_line_start = True
            else:
                time.sleep(0.002)
        sys.stdout.write(RESET)
        sys.stdout.flush()

    def finalize_collapsed_thought_summary(self) -> None:
        """Print a single compact dimmed agy-style summary line once thinking finishes."""
        if not self.thought_steps or self.expand_thoughts:
            return
        if self.thought_started_at is not None and self.thought_elapsed_s == 0:
            self.thought_elapsed_s = max(1, int(time.monotonic() - self.thought_started_at))
        n = len(self.thought_steps)
        star = "\033[1;38;2;96;165;250m✦\033[0m"
        sys.stdout.write(
            f"{star} \033[3;38;2;148;163;184mThought for {self.thought_elapsed_s}s · {n} steps\033[0m"
            f"  \033[38;2;100;116;139m(Ctrl+T 展开 · F2 切换)\033[0m\n\n"
        )
        sys.stdout.flush()

    def _finish_thought_if_open(self) -> None:
        if self.in_thought:
            if not self.thought_line_start:
                sys.stdout.write("\033[0m\n")
            sys.stdout.write("\n")
            sys.stdout.flush()
            self.in_thought = False
            self.thought_line_start = True

    def _flush_table_buf(self) -> None:
        if not self.table_buf:
            return
        buffered = self.table_buf
        was_table = self.in_table
        self.table_buf = []
        self.in_table = False
        if was_table and len(buffered) >= 2:
            for rendered in _render_markdown_table_ansi(buffered):
                sys.stdout.write(rendered + "\n")
            sys.stdout.flush()
        else:
            for ln in buffered:
                _typewriter_ansi(_style_inline_markdown(ln) + "\n")

    def _emit_complete_line(self, line: str) -> None:
        stripped = line.strip()
        if stripped.startswith("```"):
            self._flush_table_buf()
            if not self.in_code:
                self.in_code = True
                self.code_lang = stripped[3:].strip()
                sys.stdout.write(_code_block_header(self.code_lang) + "\n")
                sys.stdout.flush()
            else:
                self.in_code = False
                self.code_lang = ""
                sys.stdout.write(_code_block_footer() + "\n")
                sys.stdout.flush()
            return

        if self.in_code:
            sys.stdout.write(_highlight_code_line(line, self.code_lang))
            sys.stdout.flush()
            return

        if self.in_table:
            if _is_table_candidate_line(line):
                self.table_buf.append(line)
                return
            self._flush_table_buf()

        if self.table_buf:
            if _is_table_separator_line(line):
                self.table_buf.append(line)
                self.in_table = True
                return
            self._flush_table_buf()

        if _is_table_candidate_line(line):
            self.table_buf.append(line)
            return

        _typewriter_ansi(_style_inline_markdown(line) + "\n")

    def emit_answer(self, delta: str) -> None:
        self._finish_thought_if_open()
        self.line_buf += delta
        while "\n" in self.line_buf:
            line, self.line_buf = self.line_buf.split("\n", 1)
            self._emit_complete_line(line)

    def flush(self) -> None:
        if self.line_buf:
            trailing = self.line_buf
            self.line_buf = ""
            if self.in_code:
                sys.stdout.write(_highlight_code_line(trailing, self.code_lang))
                sys.stdout.write(_code_block_footer() + "\n")
                self.in_code = False
            else:
                self._emit_complete_line(trailing)
            sys.stdout.flush()
        self._flush_table_buf()
        if self.in_thought:
            self._finish_thought_if_open()


_ANSI_STRIP_RE = re.compile(r"\033\[[0-9;]*m|\033\]8;[^\033\x07]*(?:\033\\|\x07)")


def _visual_rows_for_line(line: str, cols: int) -> int:
    """Calculate exact terminal rows occupied by a single line using Unicode cell width (CJK/Emoji/ANSI-safe)."""
    plain = _ANSI_STRIP_RE.sub("", line)
    if not plain:
        return 1
    w = cell_len(plain)
    return max(1, (w + max(1, cols) - 1) // max(1, cols))


def _render_answer_lines_ansi(answer_md: str) -> list[str]:
    """Convert stored Markdown answer into styled ANSI lines (without trailing newlines)."""
    out: list[str] = []
    in_code = False
    code_lang = ""
    table_buf: list[str] = []
    in_table = False

    def flush_table() -> None:
        nonlocal table_buf, in_table
        if not table_buf:
            return
        if in_table and len(table_buf) >= 2:
            out.extend(_render_markdown_table_ansi(table_buf))
        else:
            for ln in table_buf:
                out.append(_style_inline_markdown(ln))
        table_buf = []
        in_table = False

    for line in answer_md.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            flush_table()
            if not in_code:
                in_code = True
                code_lang = stripped[3:].strip()
                out.append(_code_block_header(code_lang))
            else:
                in_code = False
                code_lang = ""
                out.append(_code_block_footer())
            continue
        if in_code:
            out.append(_highlight_code_line(line, code_lang).rstrip("\r\n"))
            continue
        if in_table:
            if _is_table_candidate_line(line):
                table_buf.append(line)
                continue
            flush_table()
        if table_buf:
            if _is_table_separator_line(line):
                table_buf.append(line)
                in_table = True
                continue
            flush_table()
        if _is_table_candidate_line(line):
            table_buf.append(line)
            continue
        out.append(_style_inline_markdown(line))
    flush_table()
    if in_code:
        out.append(_code_block_footer())
    return out


class _COORD(ctypes.Structure):
    _fields_ = [("X", ctypes.c_short), ("Y", ctypes.c_short)]


class _SMALL_RECT(ctypes.Structure):
    _fields_ = [
        ("Left", ctypes.c_short),
        ("Top", ctypes.c_short),
        ("Right", ctypes.c_short),
        ("Bottom", ctypes.c_short),
    ]


class _CONSOLE_SCREEN_BUFFER_INFO(ctypes.Structure):
    _fields_ = [
        ("dwSize", _COORD),
        ("dwCursorPosition", _COORD),
        ("wAttributes", ctypes.c_ushort),
        ("srWindow", _SMALL_RECT),
        ("dwMaximumWindowSize", _COORD),
    ]


def _get_console_cursor_info() -> Optional[Tuple[int, int, int]]:
    """Return exact (cursor_y, window_top, window_bottom) from Win32 Console API, or None."""
    if os.name != "nt":
        return None
    try:
        STD_OUTPUT_HANDLE = -11
        h = ctypes.windll.kernel32.GetStdHandle(STD_OUTPUT_HANDLE)
        csbi = _CONSOLE_SCREEN_BUFFER_INFO()
        if ctypes.windll.kernel32.GetConsoleScreenBufferInfo(h, ctypes.byref(csbi)):
            return (
                int(csbi.dwCursorPosition.Y),
                int(csbi.srWindow.Top),
                int(csbi.srWindow.Bottom),
            )
    except Exception:
        pass
    return None


def toggle_trace_inplace_exact(console: Console, last_turn: Dict[str, Any], turn_history: list[Dict[str, Any]]) -> None:
    """Expand/collapse thinking trajectory IN-PLACE downward from the exact Win32 cursor row of `✦ Thought...`."""
    steps = last_turn.get("steps") or []
    if not steps:
        console.print("[#64748b]当前暂无可展开的思考轨迹。[/]")
        return

    thought_y = last_turn.get("thought_y")
    info = _get_console_cursor_info()
    if thought_y is None or info is None:
        show_trace_overlay(turn_history)
        return

    y_now, win_top, _ = info
    delta_up = y_now - int(thought_y)
    # Only rewrite in-place if `✦ Thought...` is still inside the visible window above current cursor
    if delta_up <= 0 or int(thought_y) < win_top:
        show_trace_overlay(turn_history)
        return

    cols, _ = shutil.get_terminal_size((100, 30))
    new_expanded = not bool(last_turn.get("expanded"))
    elapsed_s = int(last_turn.get("elapsed_s") or 1)
    hint = "Ctrl+T 折叠 · F2 隐藏/切换" if new_expanded else "Ctrl+T 展开 · F2 隐藏/切换"
    star = "\033[38;2;96;165;250m✦\033[0m"

    lines: list[str] = [
        f"{star} \033[3;38;2;100;116;139mThought for {elapsed_s}s · {len(steps)} steps ({hint})\033[0m"
    ]
    if new_expanded:
        clean_steps: list[str] = []
        for raw_s in steps:
            for seg in (format_thought_steps(raw_s) or [raw_s.strip()]):
                if seg and seg not in clean_steps:
                    clean_steps.append(seg)
        for idx, s in enumerate(clean_steps, 1):
            lines.append(f"\033[38;2;71;85;105m  │ \033[38;2;100;116;139m{idx:2d}. \033[3;38;2;148;163;184m{s}\033[0m")
    lines.append("")
    lines.extend(_render_answer_lines_ansi(str(last_turn.get("answer") or "")))
    lines.append("")
    lines.append("\033[38;2;51;65;85m" + "─" * cols + "\033[0m")

    # Move cursor to the EXACT row of `✦ Thought...`, erase below, and expand DOWNWARD (banner & question untouched!)
    sys.stdout.write(f"\033[{delta_up}A\r\033[J")
    sys.stdout.flush()
    new_info = _get_console_cursor_info()
    if new_info is not None:
        last_turn["thought_y"] = new_info[0]
    last_turn["expanded"] = new_expanded
    sys.stdout.write("\n".join(lines) + "\n")
    sys.stdout.flush()


def _parse_posix_trace_key(
    fd: int,
    *,
    read_fn=os.read,
    select_fn=select.select,
    esc_timeout_s: float = 0.05,
) -> str:
    """Read a single key or ANSI escape sequence from a raw POSIX tty fd.

    Returns one of: 'prev', 'next', 'exit', 'noop'.
    """
    first = read_fn(fd, 1)
    if not first:
        return "exit"
    if first in (b"\x14", b"\r", b"\n", b"q", b"Q", b" "):
        return "exit"
    if first == b"\x1b":
        ready, _, _ = select_fn([fd], [], [], esc_timeout_s)
        if not ready:
            return "exit"  # Standalone Esc
        second = read_fn(fd, 1)
        if second in (b"[", b"O"):
            ready2, _, _ = select_fn([fd], [], [], esc_timeout_s)
            if not ready2:
                return "noop"
            third = read_fn(fd, 1)
            seq = first + second + third
            if seq in (b"\x1b[D", b"\x1b[A", b"\x1bOD", b"\x1bOA"):
                return "prev"
            if seq in (b"\x1b[C", b"\x1b[B", b"\x1bOC", b"\x1bOB"):
                return "next"
        return "noop"
    return "noop"


def show_trace_overlay(turn_history: list[Dict[str, Any]], start_idx: Optional[int] = None) -> None:
    """Interactive multi-turn Thinking Trajectory viewer in VT100 Alt-Screen:
    zero banner overwrite, zero scrollback duplication, zero viewport jump.
    Use Left/Right arrows to switch between Turn #1, #2, ..., and Esc/Ctrl+T/q to return.
    """
    valid = [t for t in turn_history if t.get("steps")]
    if not valid:
        return
    pos = (len(valid) - 1) if start_idx is None else max(0, min(len(valid) - 1, start_idx))

    posix_fd: Optional[int] = None
    posix_old_attrs: Any = None
    if os.name != "nt":
        import termios
        import tty

        try:
            posix_fd = sys.stdin.fileno()
            posix_old_attrs = termios.tcgetattr(posix_fd)
            tty.setraw(posix_fd)
        except Exception:
            posix_fd = None
            posix_old_attrs = None

    sys.stdout.write("\033[?1049h")
    sys.stdout.flush()
    try:
        while True:
            turn = valid[pos]
            steps = turn.get("steps") or []
            elapsed_s = int(turn.get("elapsed_s") or 1)
            prompt = str(turn.get("prompt") or "")
            turn_no = int(turn.get("turn_no") or (pos + 1))

            sys.stdout.write("\033[H\033[2J")
            nav_hint = f"  [←/→ 切换轮次 {pos + 1}/{len(valid)}]" if len(valid) > 1 else ""
            sys.stdout.write(
                f"\033[1;38;2;66;133;244m✦\033[0m \033[1;38;2;226;232;240mThinking Trajectory · 第 {turn_no} 轮\033[0m "
                f"\033[38;2;148;163;184m({elapsed_s}s · {len(steps)} steps){nav_hint}\033[0m\r\n"
            )
            if prompt:
                sys.stdout.write(f"\033[38;2;96;165;250m❯ \033[38;2;226;232;240m{prompt}\033[0m\r\n")
            sys.stdout.write("\033[38;2;51;65;85m" + "─" * 64 + "\033[0m\r\n\r\n")
            for idx, s in enumerate(steps, start=1):
                sys.stdout.write(f"\033[38;2;71;85;105m  {idx:>2}. │ \033[3;38;2;203;213;225m{s}\033[0m\r\n")
            sys.stdout.write(
                "\r\n\033[38;2;100;116;139m←/→ 切换其他问题的思考轨迹  ·  按 Ctrl+T / Esc / Enter / q 返回原视角...\033[0m"
            )
            sys.stdout.flush()

            if os.name == "nt":
                import msvcrt
                ch = msvcrt.getwch()
                if ch in ("\x00", "\xe0"):
                    ext_ch = msvcrt.getwch()
                    if ext_ch in ("K", "H"):  # Left / Up
                        pos = (pos - 1) % len(valid)
                        continue
                    if ext_ch in ("M", "P"):  # Right / Down
                        pos = (pos + 1) % len(valid)
                        continue
                    continue
                if ch in ("\x14", "\x1b", "\r", "\n", "q", "Q", " "):
                    break
            else:
                if posix_fd is None:
                    break
                action = _parse_posix_trace_key(posix_fd)
                if action == "prev":
                    pos = (pos - 1) % len(valid)
                    continue
                if action == "next":
                    pos = (pos + 1) % len(valid)
                    continue
                if action == "exit":
                    break
    except Exception:
        pass
    finally:
        if posix_fd is not None and posix_old_attrs is not None:
            try:
                import termios
                termios.tcsetattr(posix_fd, termios.TCSADRAIN, posix_old_attrs)
            except Exception:
                pass
        sys.stdout.write("\033[?1049l")
        sys.stdout.flush()


def print_full_trace(console: Console, steps: list[str], elapsed_s: int) -> None:
    """Expand and display the complete thinking trajectory of the latest turn."""
    if not steps:
        console.print("[#64748b]当前会话暂无可展开的思考轨迹。[/]")
        return
    star = Text("✦ ", style="bold #4285f4")
    hdr = Text.assemble(star, (f"Thinking Trajectory ({elapsed_s}s · {len(steps)} steps)", "bold #94a3b8"))
    console.print()
    console.print(hdr)
    clean_steps: list[str] = []
    for raw_step in steps:
        for seg in (format_thought_steps(raw_step) or [raw_step.strip()]):
            if seg and seg not in clean_steps:
                clean_steps.append(seg)
    for idx, step in enumerate(clean_steps, 1):
        if step.startswith("⚙ "):
            console.print(Text.assemble(("│ ", "#475569"), (f"{idx:2d}. ", "#64748b"), (step, "#7dd3fc")))
        else:
            console.print(Text.assemble(("│ ", "#475569"), (f"{idx:2d}. ", "#64748b"), (step, "italic #94a3b8")))
    console.print()


def _truncate_for_cols(text: str, max_cols: int) -> str:
    """Truncate text cleanly by Unicode terminal cell width (CJK/Emoji-safe) so rolling line never wraps."""
    if max_cols <= 1:
        return "…" if text else ""
    if cell_len(text) <= max_cols:
        return text
    width = 0
    out = []
    for ch in text:
        cw = get_character_cell_size(ch)
        if width + cw > max_cols - 1:
            out.append("…")
            break
        out.append(ch)
        width += cw
    return "".join(out)


def _quota_ansi_fg(rem: int) -> str:
    if rem <= 15:
        return "\033[38;2;248;113;113m"
    if rem <= 40:
        return "\033[38;2;251;191;36m"
    return "\033[38;2;52;211;153m"


def _render_ansi_status_bar(st: Optional[Dict[str, Any]], *, busy: bool = True) -> str:
    """Render a single-row ANSI dark-slate bottom status bar to keep pinned while streaming."""
    BG = "\033[48;2;15;23;42m"
    RESET = "\033[0m"
    if not st or not st.get("ok"):
        return f"{BG}\033[1;38;2;248;113;113m ● 网页桥离线\033[0m{BG}\033[K{RESET}"

    ext = st.get("extension") or {}
    connected = bool(st.get("extension_connected"))
    sess = st.get("session") or {}
    off = (st.get("usage") or {}).get("official") or {}

    parts: list[str] = []
    if not connected:
        parts.append("\033[1;38;2;248;113;113m● 扩展未连")
    elif busy or sess.get("busy"):
        parts.append("\033[1;38;2;251;191;36m● 生成中")
    else:
        parts.append("\033[1;38;2;52;211;153m● 网页桥")

    cur_pct = off.get("currentPct")
    wk_pct = off.get("weeklyPct")
    if isinstance(cur_pct, (int, float)):
        cur_rem = max(0, int(100 - cur_pct))
        q = f"\033[0m{BG}{_quota_ansi_fg(cur_rem)}网页余 \033[1m{cur_rem}%"
        if isinstance(wk_pct, (int, float)):
            wk_rem = max(0, int(100 - wk_pct))
            q += f"\033[0m{BG}\033[38;2;71;85;105m · {_quota_ansi_fg(wk_rem)}周余 {wk_rem}%"
        parts.append(q)
    else:
        parts.append(f"\033[0m{BG}\033[38;2;148;163;184m配额 /usage")

    turns = int(sess.get("turn_count") or 0)
    if turns:
        parts.append(f"\033[0m{BG}\033[38;2;96;165;250m{turns} 轮")

    chat_label, chat_is_new = _format_hud_chat_label(st, max_cols=_hud_chat_budget())
    if chat_label:
        if chat_is_new:
            parts.append(f"\033[0m{BG}\033[1;38;2;56;189;248m{chat_label}")
        else:
            parts.append(f"\033[0m{BG}\033[38;2;56;189;248m对话 \033[1m{chat_label}")

    model = ext.get("active_model") or "Web"
    think = f"·{ext['thinking_level']}" if ext.get("thinking_level") else ""
    default_mode = str(((st or {}).get("config") or {}).get("gemini_mode") or "task").title()
    mode = ext.get("chat_mode") or default_mode
    parts.append(f"\033[0m{BG}\033[1;38;2;167;139;250m{model}{think}\033[0m{BG}\033[38;2;71;85;105m · \033[38;2;203;213;225m{mode}")

    sep = f"\033[0m{BG}\033[38;2;51;65;85m │ "
    return f"{BG} " + sep.join(parts) + f"\033[0m{BG}\033[38;2;100;116;139m  /help\033[K{RESET}"


def status_bar_draw_sequence(bar: str, term_size: Any) -> str:
    """Return the escape sequence that paints `bar` on the last terminal row.

    Kept as a pure function so the positioning logic is testable without a tty.

    Two bugs are encoded here as negative requirements:
      1. No `CSI r` (set scroll region). Windows Terminal does not honour
         `CSI 1;{n}r` like xterm, which put the bar in the middle of the
         transcript instead of on the bottom row.
      2. No reliance on `CSI 7`/`CSI 8` (save/restore cursor). The spinner thread
         writes between the save and the restore, so the restore landed on the
         wrong row and shorter content left fragments of the previous line
         (e.g. "N on - T sk" instead of "Neon - Task").
    Absolute positioning plus an explicit erase-to-end-of-line is deterministic,
    and the cursor is parked on the last content row afterwards so body output
    does not clobber the bar.
    """
    rows = int(getattr(term_size, "lines", 0) or 0)
    if rows < 6:
        return ""
    return f"\033[{rows};1H\033[2K{bar}\033[{rows - 1};1H"


_POSIX_SHELL_UNESCAPE_RE = re.compile(r'\\([ \t\'"()\[\]&;<>|*?$`!])')
_PATH_TOKEN_RE = re.compile(
    r'"([^"]+)"|\'([^\']+)\'|((?:\\[ \t\'"()\[\]&;<>|*?$`!]|[^\s])+)'
)


def extract_path_tokens(text: str) -> list[str]:
    """Split a line into quoted or bare tokens. Drag-and-drop paths arrive this way."""
    out: list[str] = []
    for match in _PATH_TOKEN_RE.finditer(text or ""):
        token = match.group(1) or match.group(2) or match.group(3)
        if token:
            out.append(token)
    return out


def resolve_attach_path(raw: str) -> Optional[Path]:
    """Resolve a path typed or dropped into the CLI, including Windows paths in WSL."""
    text = (raw or "").strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        text = text[1:-1].strip()
    if not text:
        return None
    candidate = Path(os.path.expanduser(text))
    if candidate.is_file():
        return Path(os.path.abspath(candidate))
    if "\\" in text:
        unescaped = _POSIX_SHELL_UNESCAPE_RE.sub(r"\1", text)
        if unescaped != text:
            alt_posix = Path(os.path.expanduser(unescaped))
            if alt_posix.is_file():
                return Path(os.path.abspath(alt_posix))
    try:
        from bridge import wsl_proc

        if wsl_proc.is_wsl():
            converted = wsl_proc.windows_to_wsl_path(text)
            if converted:
                alt = Path(converted)
                if alt.is_file():
                    return Path(os.path.abspath(alt))
    except Exception:
        return None
    return None


def parse_attach_command(arg: str) -> Tuple[list[Path], str]:
    """Split `/attach` arguments into leading file paths and an optional inline prompt.

    Supports:
      - `/attach <path>` or `/attach <p1> <p2>` -> queues files for the next message
      - `/attach <path> <prompt>` or `/attach "<path>" <prompt>` -> attaches & sends now
      - unquoted paths containing spaces (with or without a trailing prompt)
    """
    text = (arg or "").strip()
    if not text:
        return [], ""

    whole = resolve_attach_path(text)
    if whole is not None:
        return [whole], ""

    matches = list(_PATH_TOKEN_RE.finditer(text))
    if not matches:
        return [], text

    paths: list[Path] = []
    last_end = 0
    for match in matches:
        token = match.group(1) or match.group(2) or match.group(3) or ""
        resolved = resolve_attach_path(token)
        if resolved is None:
            break
        paths.append(resolved)
        last_end = match.end()

    if paths:
        return paths, text[last_end:].strip()

    # Fallback: an unquoted path containing spaces followed by a trailing prompt.
    if not (matches[0].group(1) or matches[0].group(2)):
        max_span = min(len(matches), 8)
        for end_idx in range(max_span, 1, -1):
            prefix = text[matches[0].start() : matches[end_idx - 1].end()]
            resolved = resolve_attach_path(prefix)
            if resolved is not None:
                return [resolved], text[matches[end_idx - 1].end() :].strip()

    return [], text


def _handle_attach_command(
    arg: str,
    queued_attachments: list[str],
    console: Console,
    send_turn: Callable[[str], Any],
) -> None:
    """Execute `/attach [path... [prompt] | clear]` inside the interactive CLI."""
    if not arg:
        if queued_attachments:
            for i, path in enumerate(queued_attachments, 1):
                console.print(f"[#94a3b8]{i}. {rich_escape(str(path))}[/]")
        else:
            console.print("[#94a3b8]待发送附件为空。用 /attach <路径> [问题]，或把文件拖进终端。[/]")
        return

    if arg.lower() == "clear":
        queued_attachments.clear()
        console.print("[#94a3b8]已清空待发送附件。[/]")
        return

    found, trailing_prompt = parse_attach_command(arg)
    if not found:
        tokens = extract_path_tokens(arg)
        if len(tokens) > 1 and not arg.startswith(('"', "'")):
            console.print(f"[bold #ef4444]找不到文件:[/] {tokens[0]} [#94a3b8]（若路径含空格请加引号）[/]")
        else:
            console.print(f"[bold #ef4444]找不到文件:[/] {rich_escape(str(tokens[0] if tokens else arg))}")
        return

    for path in found:
        text_path = str(path)
        if text_path not in queued_attachments:
            queued_attachments.append(text_path)

    if not trailing_prompt:
        console.print(
            f"[#22c55e]已加入下一条消息（共 {len(queued_attachments)} 个）。接下来输入问题并回车即发送。[/]"
        )
        return

    outgoing = compose_prompt_with_attachments(trailing_prompt, list(queued_attachments))
    console.print(
        f"[#94a3b8]附带 {len(queued_attachments)} 个文件："
        + "、".join(Path(p).name for p in queued_attachments)
        + "[/]"
    )
    queued_attachments.clear()
    send_turn(outgoing)


def line_is_only_attachments(text: str) -> Optional[list[Path]]:
    """If the whole line is one or more existing files, return them. Otherwise None.

    A sentence that merely mentions a path must not be swallowed: any token that
    is not a file makes this return None so the line is sent as a normal prompt.
    """
    tokens = extract_path_tokens(text)
    if not tokens:
        return None
    # `/attach` is a command; `/home/stan/a.zip` is a path. A slash command has
    # no further slash in its first token.
    first = tokens[0]
    if first.startswith("/") and first.count("/") == 1:
        return None
    resolved: list[Path] = []
    for token in tokens:
        path = resolve_attach_path(token)
        if path is None:
            return None
        resolved.append(path)
    return resolved


def compose_prompt_with_attachments(text: str, paths: list[str]) -> str:
    """Prepend `@attach` directives. The server already turns those into uploads."""
    lines = [f'@attach:"{p.replace(chr(34), "")}"' for p in paths if p]
    body = (text or "").strip()
    if body:
        lines.append(body)
    return "\n".join(lines)


def stream_rich(
    console: Console,
    client: httpx.Client,
    base_url: str,
    token: str,
    prompt: str,
    *,
    trace_mode: str = "collapsed",
    last_trace_store: Optional[Dict[str, Any]] = None,
    state_cache: Optional[Dict[str, Any]] = None,
) -> int:
    """True zero-flicker streaming with Gemini ✦ rolling single-line thinking (agy style), pinned bottom bar, and One-Dark code highlighting."""
    url = f"{base_url}/v1beta/models/gemini-web:streamGenerateContent?alt=sse"
    # Start from the client headers: they carry X-Bridge-Session and the "render it myself"
    # flag. Building a fresh dict here silently dropped both, so the server kept printing a
    # summary of the turn the TUI then rendered again.
    client_headers = getattr(client, "headers", None)
    headers = (
        {k: v for k, v in client_headers.items() if k.lower() not in {"content-length", "host"}}
        if hasattr(client_headers, "items")
        else {}
    )
    headers["x-goog-api-key"] = token
    headers["Content-Type"] = "application/json"
    payload = {"contents": [{"role": "user", "parts": [{"text": prompt}]}]}

    expand_thoughts = trace_mode == "expanded"
    hide_thoughts = trace_mode == "hidden"
    renderer = _StreamRenderer(expand_thoughts=expand_thoughts)
    answer_chunks: list[str] = []
    has_answer = False
    has_output = False
    spinner_lock = threading.Lock()
    spinner_stop = threading.Event()
    spinner_active = True
    started_at = time.monotonic()
    rolling_step = ""

    # The pinned bar lives on the last terminal row. It must NOT touch the scroll
    # region (CSI r): Windows Terminal does not honour `CSI 1;{n}r` the way xterm
    # does, so the bar used to land in the middle of the transcript. It also must
    # not rely on DECSC/DECRC (CSI 7 / CSI 8) alone, because the spinner thread
    # writes between the save and the restore and the restore then lands on the
    # wrong row -- that is what left fragments like "N on - T sk" behind when the
    # new line was shorter than the old one.
    #
    # Strategy: lock, jump to the last row, erase it, draw, then jump back to the
    # row we came from. Every writer goes through the same lock so the two can
    # never interleave.
    def _draw_status_bar(bar: str) -> None:
        sys.stdout.write(status_bar_draw_sequence(bar, shutil.get_terminal_size((100, 30))))
        sys.stdout.flush()

    def _pin_status_bar(busy: bool = True) -> None:
        st = (state_cache or {}).get("data")
        with spinner_lock:
            _draw_status_bar(_render_ansi_status_bar(st, busy=busy))

    def _unpin_status_bar() -> None:
        _, rows = shutil.get_terminal_size((100, 30))
        with spinner_lock:
            sys.stdout.write("\033[r")
            if rows >= 6:
                sys.stdout.write(f"\033[{rows};1H\033[2K")
            sys.stdout.flush()

    spinner_lines = 1

    def _spin_loop() -> None:
        nonlocal spinner_lines
        stars = [
            "\033[1;38;2;66;133;244m✦\033[0m",   # Gemini Blue
            "\033[1;38;2;155;114;203m✧\033[0m",  # Gemini Purple
            "\033[1;38;2;217;101;112m✦\033[0m",  # Gemini Coral
            "\033[1;38;2;56;189;248m✧\033[0m",   # Gemini Cyan
        ]
        idx = 0
        while not spinner_stop.is_set():
            elapsed = int(time.monotonic() - started_at)
            cols, rows = shutil.get_terminal_size((100, 30))
            with spinner_lock:
                if spinner_active:
                    prefix = f"Thinking ({elapsed}s)" if elapsed >= 1 else "Thinking..."
                    header = f"{stars[idx % len(stars)]} \033[3;38;2;100;116;139m{prefix}\033[0m"
                    if rolling_step:
                        avail = max(16, cols - 6)
                        preview = _truncate_for_cols(rolling_step, avail)
                        sub = f"\033[38;2;71;85;105m  │ \033[3;38;2;100;116;139m{preview}\033[0m"
                        if spinner_lines == 2:
                            sys.stdout.write(f"\033[1A\r\033[2K{header}\n\r\033[2K{sub}")
                        else:
                            sys.stdout.write(f"\r\033[2K{header}\n\r\033[2K{sub}")
                            spinner_lines = 2
                    else:
                        if spinner_lines == 2:
                            sys.stdout.write(f"\r\033[2K\033[1A\r\033[2K{header}")
                            spinner_lines = 1
                        else:
                            sys.stdout.write(f"\r\033[2K{header}")
                    if idx % 10 == 0 and rows >= 6:
                        _draw_status_bar(
                            _render_ansi_status_bar((state_cache or {}).get("data"), busy=True)
                        )
                        # Body output resumes from the row above the bar.
                        sys.stdout.write(f"\033[{rows - 1};1H")
                    sys.stdout.flush()
            idx += 1
            spinner_stop.wait(0.16)

    spin_thread = threading.Thread(target=_spin_loop, daemon=True)

    def clear_spinner() -> None:
        nonlocal spinner_active, spinner_lines
        spinner_stop.set()
        with spinner_lock:
            if spinner_active:
                _, rows = shutil.get_terminal_size((100, 30))
                if spinner_lines == 2:
                    sys.stdout.write("\r\033[2K\033[1A\r\033[2K")
                else:
                    sys.stdout.write("\r\033[2K")
                if rows >= 6:
                    # Erase the pinned bar row before streaming body lines scroll over it.
                    sys.stdout.write(f"\033[{rows};1H\033[2K\033[{rows - 1};1H")
                sys.stdout.flush()
                spinner_active = False
                spinner_lines = 1

    try:
        _pin_status_bar(busy=True)
        spin_thread.start()

        def _process_sse_line(raw_line: str) -> None:
            nonlocal has_output, has_answer, rolling_step
            line = raw_line.strip()
            if not line or not line.startswith("data: "):
                return
            try:
                frame = json.loads(line[6:])
            except Exception:
                return
            for cand in frame.get("candidates") or []:
                for part in (cand.get("content") or {}).get("parts") or []:
                    txt = part.get("text")
                    if not txt:
                        continue
                    has_output = True
                    if part.get("thought"):
                        latest = renderer.record_thought(txt)
                        if hide_thoughts:
                            continue
                        if expand_thoughts:
                            clear_spinner()
                            renderer.emit_thought_expanded(txt)
                        else:
                            with spinner_lock:
                                if latest:
                                    rolling_step = latest
                    else:
                        if not has_answer:
                            clear_spinner()
                            if not hide_thoughts:
                                cinfo = _get_console_cursor_info()
                                if last_trace_store is not None and cinfo is not None:
                                    last_trace_store["thought_y"] = cinfo[0]
                                renderer.finalize_collapsed_thought_summary()
                            has_answer = True
                        answer_chunks.append(txt)
                        renderer.emit_answer(txt)

        transient_errors = (
            httpx.ConnectError,
            httpx.RemoteProtocolError,
            httpx.ReadError,
            httpx.WriteError,
            httpx.ConnectTimeout,
        )
        retry_delays = (0.6, 1.5)
        for attempt in range(len(retry_delays) + 1):
            headers_received = False
            try:
                with client.stream("POST", url, headers=headers, json=payload, timeout=None) as resp:
                    headers_received = True
                    if resp.status_code != 200:
                        clear_spinner()
                        err_body = resp.read().decode("utf-8", errors="replace")
                        console.print(f"[bold #ef4444]HTTP {resp.status_code}:[/] {rich_escape(str(err_body))}")
                        return 1

                    buf = ""
                    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
                    for chunk_bytes in resp.iter_bytes(chunk_size=128):
                        if not chunk_bytes:
                            continue
                        buf += decoder.decode(chunk_bytes, final=False)
                        while "\n" in buf:
                            line, buf = buf.split("\n", 1)
                            _process_sse_line(line)
                    buf += decoder.decode(b"", final=True)
                    if buf.strip():
                        _process_sse_line(buf)
                break
            except transient_errors:
                # Only retry POST before the server accepts the stream; never duplicate an in-flight turn.
                if not headers_received and not has_output and attempt < len(retry_delays):
                    time.sleep(retry_delays[attempt])
                    continue
                if has_output or headers_received:
                    # Attempt lightweight recovery of the completed answer via /api/progress
                    recovered = ""
                    try:
                        ok_p, prog_data = _fetch_progress_report(client, base_url, "", full=True)
                        if ok_p and isinstance(prog_data, dict) and prog_data.get("phase") == "completed":
                            content = prog_data.get("content") or {}
                            ans_full = str(content.get("answer_preview") or "")
                            emitted = "".join(answer_chunks)
                            if emitted and ans_full and len(ans_full) > len(emitted) and ans_full.startswith(emitted):
                                recovered = ans_full[len(emitted):]
                            elif not emitted and ans_full:
                                norm_p = " ".join(str(content.get("last_user_prompt") or "").split())
                                norm_req = " ".join((prompt or "").split())
                                if norm_p and norm_req and (norm_p == norm_req or norm_req in norm_p or norm_p in norm_req):
                                    recovered = ans_full
                    except Exception:
                        recovered = ""
                    if recovered:
                        if not has_answer:
                            clear_spinner()
                            if not hide_thoughts:
                                cinfo = _get_console_cursor_info()
                                if last_trace_store is not None and cinfo is not None:
                                    last_trace_store["thought_y"] = cinfo[0]
                                renderer.finalize_collapsed_thought_summary()
                            has_answer = True
                        answer_chunks.append(recovered)
                        renderer.emit_answer(recovered)
                        break
                raise

        clear_spinner()
        if not has_answer and renderer.thought_steps and not expand_thoughts and not hide_thoughts:
            cinfo = _get_console_cursor_info()
            if last_trace_store is not None and cinfo is not None:
                last_trace_store["thought_y"] = cinfo[0]
            renderer.finalize_collapsed_thought_summary()
        renderer.flush()
        if last_trace_store is not None:
            elapsed_t = renderer.thought_elapsed_s or max(1, int(time.monotonic() - started_at))
            ans_md = "".join(answer_chunks)
            last_trace_store["prompt"] = prompt
            last_trace_store["answer"] = ans_md
            last_trace_store["expanded"] = expand_thoughts
            if renderer.thought_steps:
                last_trace_store["steps"] = list(renderer.thought_steps)
                last_trace_store["elapsed_s"] = elapsed_t
                cols, _ = shutil.get_terminal_size((100, 30))
                if hide_thoughts:
                    last_trace_store["block_rows"] = 0
                else:
                    # Exact visual rows from `✦ Thought...` through answer + trailing blank + next Rule line
                    hint = "Ctrl+T 展开 · F2 隐藏/切换"
                    hdr_line = f"✦ Thought for {elapsed_t}s · {len(renderer.thought_steps)} steps ({hint})"
                    blk: list[str] = [hdr_line]
                    if expand_thoughts:
                        for s in renderer.thought_steps:
                            blk.append(f"  │ {s}")
                    blk.append("")
                    blk.extend(_render_answer_lines_ansi(ans_md))
                    blk.append("")
                    blk.append("─" * cols)
                    last_trace_store["block_rows"] = sum(_visual_rows_for_line(ln, cols) for ln in blk)
            else:
                last_trace_store["steps"] = []
                last_trace_store["elapsed_s"] = 0
                last_trace_store["block_rows"] = 0
        if not has_output:
            console.print("[#64748b](empty response)[/]")
        return 0
    except KeyboardInterrupt:
        clear_spinner()
        renderer.flush()
        try:
            client.post(f"{base_url}/api/turn/stop", timeout=3.0)
        except Exception:
            pass
        console.print("\n[#eab308][已强行打断本轮生成][/]")
        return 130
    except Exception as exc:
        clear_spinner()
        renderer.flush()
        console.print(f"\n[bold #ef4444]Bridge connection error:[/] {rich_escape(str(exc))}")
        return 1
    finally:
        _unpin_status_bar()


def _sync_client_session_header(client: httpx.Client, session_key: str) -> None:
    """Keep the interactive REST client pointed at the currently active TUI session."""
    skey = (session_key or "").strip()
    if skey:
        client.headers["X-Bridge-Session"] = skey
    else:
        for key in list(client.headers.keys()):
            if key.lower() == "x-bridge-session":
                client.headers.pop(key, None)


class _DetachKeyWatcher:
    """Non-blocking watcher for Ctrl+B (0x02) during live turn streaming.

    Leaves Ctrl+C (SIGINT) intact by using POSIX cbreak mode instead of raw mode.
    Accepts an optional `poll_fn` callback for deterministic testing without a TTY.
    """

    def __init__(self, poll_fn: Optional[Callable[[], bool]] = None) -> None:
        self._poll_fn = poll_fn
        self._fd: Optional[int] = None
        self._saved_termios: Any = None

    def __enter__(self) -> "_DetachKeyWatcher":
        if self._poll_fn is not None:
            return self
        if os.name == "posix":
            try:
                if sys.stdin.isatty() and is_tty_foreground(sys.stdin):
                    import termios
                    import tty

                    fd = sys.stdin.fileno()
                    self._saved_termios = termios.tcgetattr(fd)
                    tty.setcbreak(fd)
                    self._fd = fd
            except Exception:
                self._fd = None
                self._saved_termios = None
        return self

    def poll(self) -> bool:
        if self._poll_fn is not None:
            return bool(self._poll_fn())
        if os.name == "posix" and self._fd is not None:
            try:
                ready, _, _ = select.select([self._fd], [], [], 0)
                if ready:
                    ch = os.read(self._fd, 1)
                    if ch == b"\x02":
                        return True
            except Exception:
                return False
            return False
        if os.name == "nt":
            try:
                import msvcrt

                while msvcrt.kbhit():
                    ch = msvcrt.getch()
                    if ch == b"\x02":
                        return True
                    if ch == b"\x03":
                        raise KeyboardInterrupt()
            except KeyboardInterrupt:
                raise
            except Exception:
                return False
        return False

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._fd is not None and self._saved_termios is not None:
            try:
                import termios

                termios.tcsetattr(self._fd, termios.TCSADRAIN, self._saved_termios)
            except Exception:
                pass
        self._fd = None
        self._saved_termios = None


def attach_job_live(
    console: Console,
    manager: TuiTaskManager,
    session: TuiTaskSession,
    job: TurnJob,
    *,
    trace_mode: str = "collapsed",
    last_trace_store: Optional[Dict[str, Any]] = None,
    state_cache: Optional[Dict[str, Any]] = None,
    poll_detach_key: Optional[Callable[[], bool]] = None,
) -> Tuple[str, str]:
    """Attach live to a background `TurnJob` with `Ctrl+B` detach and `Ctrl+C` cancel.

    Returns `(outcome, answer_text)` where `outcome` is one of:
    `"done"`, `"detached"`, `"cancelled"`, `"error"`.
    """
    expand_thoughts = trace_mode == "expanded"
    hide_thoughts = trace_mode == "hidden"
    renderer = _StreamRenderer(expand_thoughts=expand_thoughts)
    answer_chunks: list[str] = []
    has_answer = False
    has_output = False
    spinner_lock = threading.Lock()
    spinner_stop = threading.Event()
    spinner_active = True
    started_at = job.started_at
    rolling_step = ""

    with job.cond:
        job.attached = True
        job.unseen_done = False

    def _draw_status_bar(bar: str) -> None:
        sys.stdout.write(status_bar_draw_sequence(bar, shutil.get_terminal_size((100, 30))))
        sys.stdout.flush()

    def _pin_status_bar(busy: bool = True) -> None:
        st = (state_cache or {}).get("data")
        with spinner_lock:
            _draw_status_bar(_render_ansi_status_bar(st, busy=busy))

    def _unpin_status_bar() -> None:
        _, rows = shutil.get_terminal_size((100, 30))
        with spinner_lock:
            sys.stdout.write("\033[r")
            if rows >= 6:
                sys.stdout.write(f"\033[{rows};1H\033[2K")
            sys.stdout.flush()

    spinner_lines = 1

    def _spin_loop() -> None:
        nonlocal spinner_lines
        stars = [
            "\033[1;38;2;66;133;244m✦\033[0m",
            "\033[1;38;2;155;114;203m✧\033[0m",
            "\033[1;38;2;217;101;112m✦\033[0m",
            "\033[1;38;2;56;189;248m✧\033[0m",
        ]
        idx = 0
        while not spinner_stop.is_set():
            elapsed = max(0, int(time.monotonic() - started_at))
            cols, rows = shutil.get_terminal_size((100, 30))
            with spinner_lock:
                if spinner_active:
                    prefix = f"Thinking {elapsed}s" if elapsed >= 1 else "Thinking…"
                    hint_txt = f"#{session.index} · Ctrl+B 后台 · Ctrl+C 中断"
                    head_budget = max(12, cols - 4)
                    full_plain = f"{prefix}  ·  {hint_txt}"
                    if cell_len(full_plain) <= head_budget:
                        header = (
                            f"{stars[idx % len(stars)]} "
                            f"\033[3;38;2;148;163;184m{prefix}\033[0m"
                            f"  \033[38;2;100;116;139m·  {hint_txt}\033[0m"
                        )
                    else:
                        header = f"{stars[idx % len(stars)]} \033[3;38;2;148;163;184m{_truncate_for_cols(prefix, head_budget)}\033[0m"
                    if rolling_step:
                        avail = max(16, cols - 6)
                        preview = _truncate_for_cols(rolling_step, avail)
                        sub = f"\033[38;2;71;85;105m  │ \033[3;38;2;100;116;139m{preview}\033[0m"
                        if spinner_lines == 2:
                            sys.stdout.write(f"\033[1A\r\033[2K{header}\n\r\033[2K{sub}")
                        else:
                            sys.stdout.write(f"\r\033[2K{header}\n\r\033[2K{sub}")
                            spinner_lines = 2
                    else:
                        if spinner_lines == 2:
                            sys.stdout.write(f"\r\033[2K\033[1A\r\033[2K{header}")
                            spinner_lines = 1
                        else:
                            sys.stdout.write(f"\r\033[2K{header}")
                    if idx % 10 == 0 and rows >= 6:
                        _draw_status_bar(
                            _render_ansi_status_bar((state_cache or {}).get("data"), busy=True)
                        )
                        sys.stdout.write(f"\033[{rows - 1};1H")
                    sys.stdout.flush()
            idx += 1
            spinner_stop.wait(0.16)

    spin_thread = threading.Thread(target=_spin_loop, daemon=True)

    def clear_spinner() -> None:
        nonlocal spinner_active, spinner_lines
        spinner_stop.set()
        with spinner_lock:
            if spinner_active:
                _, rows = shutil.get_terminal_size((100, 30))
                if spinner_lines == 2:
                    sys.stdout.write("\r\033[2K\033[1A\r\033[2K")
                else:
                    sys.stdout.write("\r\033[2K")
                if rows >= 6:
                    sys.stdout.write(f"\033[{rows};1H\033[2K\033[{rows - 1};1H")
                sys.stdout.flush()
                spinner_active = False
                spinner_lines = 1

    def _emit_event(kind: str, txt: str) -> None:
        nonlocal has_output, has_answer, rolling_step
        has_output = True
        if kind == "thought":
            latest = renderer.record_thought(txt)
            if hide_thoughts:
                return
            if expand_thoughts:
                clear_spinner()
                renderer.emit_thought_expanded(txt)
            else:
                with spinner_lock:
                    if latest:
                        rolling_step = latest
        else:
            if not has_answer:
                clear_spinner()
                if not hide_thoughts:
                    cinfo = _get_console_cursor_info()
                    if last_trace_store is not None and cinfo is not None:
                        last_trace_store["thought_y"] = cinfo[0]
                    renderer.finalize_collapsed_thought_summary()
                has_answer = True
            answer_chunks.append(txt)
            renderer.emit_answer(txt)

    cursor = 0
    final_status = "running"
    final_error = ""
    detached = False

    try:
        _pin_status_bar(busy=True)
        spin_thread.start()
        with _DetachKeyWatcher(poll_fn=poll_detach_key) as watcher:
            while True:
                batch, cursor, final_status, final_error = job.read_events_since(cursor, wait_s=0.05)
                for kind, txt in batch:
                    _emit_event(kind, txt)
                if final_status != "running":
                    # Drain any trailing events that arrived concurrently with finish().
                    tail, cursor, final_status, final_error = job.read_events_since(cursor, wait_s=0.0)
                    for kind, txt in tail:
                        _emit_event(kind, txt)
                    break
                if watcher.poll():
                    detached = True
                    job.detach()
                    break

        clear_spinner()
        if detached:
            renderer.flush()
            console.print(
                f"\n[#38bdf8][已切入后台][/] 会话 [bold]#{session.index}[/] 仍在继续执行。"
                "输入 [bold #7dd3fc]/new [问题][/] 新开并发会话，"
                "[bold #7dd3fc]/tasks[/] 查看全部任务，"
                f"[bold #7dd3fc]/task {session.index}[/] 随时切回。"
            )
            return "detached", ""

        if final_status == "error":
            renderer.flush()
            console.print(f"\n[bold #ef4444]{rich_escape(str(final_error or 'Task failed'))}[/]")
            with job.cond:
                job.attached = False
                job.unseen_done = False
            return "error", ""

        if final_status == "cancelled":
            renderer.flush()
            console.print(f"\n[#eab308][会话 #{session.index} 任务已中断][/]")
            with job.cond:
                job.attached = False
                job.unseen_done = False
            return "cancelled", ""

        if not has_answer and renderer.thought_steps and not expand_thoughts and not hide_thoughts:
            cinfo = _get_console_cursor_info()
            if last_trace_store is not None and cinfo is not None:
                last_trace_store["thought_y"] = cinfo[0]
            renderer.finalize_collapsed_thought_summary()
        renderer.flush()
        ans_md = "".join(answer_chunks)
        if last_trace_store is not None:
            elapsed_t = renderer.thought_elapsed_s or max(1, job.elapsed_s)
            last_trace_store["prompt"] = job.prompt
            last_trace_store["answer"] = ans_md
            last_trace_store["expanded"] = expand_thoughts
            if renderer.thought_steps:
                last_trace_store["steps"] = list(renderer.thought_steps)
                last_trace_store["elapsed_s"] = elapsed_t
                cols, _ = shutil.get_terminal_size((100, 30))
                if hide_thoughts:
                    last_trace_store["block_rows"] = 0
                else:
                    hint_txt = "Ctrl+T 展开 · F2 隐藏/切换"
                    hdr_line = f"✦ Thought for {elapsed_t}s · {len(renderer.thought_steps)} steps ({hint_txt})"
                    blk: list[str] = [hdr_line]
                    if expand_thoughts:
                        for s in renderer.thought_steps:
                            blk.append(f"  │ {s}")
                    blk.append("")
                    blk.extend(_render_answer_lines_ansi(ans_md))
                    blk.append("")
                    blk.append("─" * cols)
                    last_trace_store["block_rows"] = sum(_visual_rows_for_line(ln, cols) for ln in blk)
            else:
                last_trace_store["steps"] = []
                last_trace_store["elapsed_s"] = 0
                last_trace_store["block_rows"] = 0
        if not has_output:
            console.print("[#64748b](empty response)[/]")
        with job.cond:
            job.attached = False
            job.unseen_done = False
        return "done", ans_md
    except KeyboardInterrupt:
        clear_spinner()
        renderer.flush()
        with job.cond:
            job.attached = False
            job.unseen_done = False
        manager.cancel_job(job)
        console.print(f"\n[#eab308][已强行打断会话 #{session.index} 的本轮生成][/]")
        return "cancelled", ""
    finally:
        clear_spinner()
        with job.cond:
            if job.status == "running" and not detached:
                job.attached = False
        _unpin_status_bar()


def _render_tasks_table(
    console: Console,
    task_manager: TuiTaskManager,
    *,
    client: Optional[httpx.Client] = None,
    base_url: str = "",
) -> None:
    if client is not None and base_url:
        _sync_sessions_meta_from_bridge(
            client,
            base_url,
            task_manager,
            fetch_slots=True,
            drop_stale_primary=True,
        )
    tbl = Table(
        title=f"[bold #7dd3fc]并发任务会话[/] [#64748b](当前 #{task_manager.active_index})[/]",
        box=box.SIMPLE_HEAD,
        border_style="#334155",
        header_style="bold #7dd3fc",
        padding=(0, 1),
    )
    tbl.add_column("#", style="bold #60a5fa", no_wrap=True)
    tbl.add_column("当前", justify="center", no_wrap=True)
    tbl.add_column("Session", style="#cbd5e1", no_wrap=True)
    tbl.add_column("状态", no_wrap=True)
    tbl.add_column("轮数", justify="right", style="#94a3b8")
    tbl.add_column("标题", style="#e2e8f0")
    for sess in task_manager.list_sessions():
        is_cur = "●" if sess.index == task_manager.active_index else ""
        job = sess.current_job
        if sess.is_running and job:
            st_lbl = f"[bold #eab308]● 运行中 ({job.elapsed_s}s)[/]"
        elif sess.has_unseen_result and job:
            if job.status == "done":
                st_lbl = f"[bold #22c55e]✓ 已完成 (未读 · {job.elapsed_s}s)[/]"
            else:
                st_lbl = "[bold #ef4444]✗ 出错 (未读)[/]"
        elif job and job.status == "done":
            st_lbl = "[#38bdf8]● 空闲 (已读)[/]"
        elif job and job.status == "cancelled":
            st_lbl = "[#94a3b8]○ 已中断[/]"
        elif job and job.status == "error":
            st_lbl = "[#ef4444]○ 上轮出错[/]"
        elif sess.web_phase in {"thinking", "generating", "tool_call", "waiting_response"}:
            st_lbl = f"[bold #eab308]● 网页运行中 ({sess.web_phase})[/]"
        elif sess.web_phase == "waiting_approval":
            st_lbl = "[bold #f97316]⚠ 网页等待确认[/]"
        elif sess.web_phase == "error":
            st_lbl = "[#ef4444]○ 网页出错[/]"
        else:
            st_lbl = "[#64748b]○ 空闲[/]"
        tbl.add_row(
            str(sess.index),
            f"[bold #38bdf8]{is_cur}[/]" if is_cur else "",
            sess.session_key or "default",
            st_lbl,
            str(sess.turn_count),
            sess.title,
        )
    console.print(tbl)
    console.print(
        "[#94a3b8]提示: /task <编号> 切换 · /new [问题] 开新并发会话 · "
        "/bg <问题> 后台并行跑 · /task close <编号> 关闭空闲会话[/]"
    )


def _close_backend_slot_for_session(client: httpx.Client, base_url: str, session_key: str) -> None:
    if not session_key:
        return
    try:
        r = client.get(f"{base_url}/api/slots", timeout=5.0)
        if r.status_code != 200:
            return
        for s in (r.json() or {}).get("slots") or []:
            if s.get("session_key") == session_key and s.get("slot_id") and s.get("slot_id") != "slot_0":
                client.post(f"{base_url}/api/slots/{s['slot_id']}/close", timeout=10.0)
                break
    except Exception:
        pass


def _consume_queued_attachments(prompt_text: str, queued_attachments: list[str], console: Console) -> str:
    if not queued_attachments:
        return prompt_text
    outgoing = compose_prompt_with_attachments(prompt_text, list(queued_attachments))
    console.print(
        f"[#94a3b8]附带 {len(queued_attachments)} 个文件："
        + "、".join(Path(p).name for p in queued_attachments)
        + "[/]"
    )
    queued_attachments.clear()
    return outgoing


def _handle_multitask_command(
    user_in: str,
    *,
    console: Console,
    client: httpx.Client,
    base_url: str,
    task_manager: TuiTaskManager,
    send_turn: Callable[[str], Tuple[int, str]],
    present_session: Callable[[TuiTaskSession], None],
    prepare_prompt: Callable[[str], str],
    queued_attachments: list[str],
) -> bool:
    """Handle `/tasks`, `/task`, `/switch`, `/bg`, and smart concurrent `/new`."""
    low = user_in.lower()

    if low in {"/tasks", "/task", "/switch"} or low.startswith(("/tasks ", "/task ", "/switch ")):
        cmd_word = user_in.split(" ", 1)[0]
        arg = user_in[len(cmd_word) :].strip()
        if not arg:
            _render_tasks_table(console, task_manager, client=client, base_url=base_url)
            return True
        parts = arg.split(None, 1)
        sub = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""
        if sub == "new":
            prev_idx = task_manager.active_index
            new_sess = task_manager.create_session(switch=True)
            if new_sess is None:
                console.print("[#eab308]已达到并发会话上限，请先关闭一个空闲会话。[/]")
                return True
            _sync_client_session_header(client, new_sess.session_key)
            note = f"（原会话 #{prev_idx} 保留，输入 /task {prev_idx} 可随时切回）"
            console.print(f"[#38bdf8]已新开并发会话 #{new_sess.index}[/] [#94a3b8]{rich_escape(str(note))}[/]")
            if rest:
                outgoing = _consume_queued_attachments(rest, queued_attachments, console)
                send_turn(outgoing)
            return True
        if sub in {"close", "rm", "del", "delete"}:
            if not rest:
                console.print("[#eab308]用法: /task close <会话编号>[/]")
                return True
            raw_idx = rest.split()[0].lstrip("#")
            if not raw_idx.isdigit():
                console.print(f"[bold #ef4444]无效会话编号:[/] {rest}")
                return True
            idx = int(raw_idx)
            target = task_manager.get_session(idx)
            skey = target.session_key if target else ""
            ok, err = task_manager.remove_session(idx)
            if not ok:
                console.print(f"[bold #ef4444]{rich_escape(str(err))}[/]")
                return True
            if err == "reset":
                _sync_client_session_header(client, task_manager.active_session.session_key)
                console.print(f"[#22c55e]已清空并重置会话 #{idx}[/] [#94a3b8]（已清除历史记录）[/]")
                return True
            _close_backend_slot_for_session(client, base_url, skey)
            _sync_client_session_header(client, task_manager.active_session.session_key)
            console.print(f"[#22c55e]已关闭会话 #{idx}[/] [#94a3b8]（当前已切到会话 #{task_manager.active_index}）[/]")
            return True
        raw_idx = sub.lstrip("#")
        if raw_idx.isdigit():
            idx = int(raw_idx)
            target = task_manager.switch_session(idx)
            if target is None:
                console.print(f"[bold #ef4444]不存在会话 #{idx}[/] [#94a3b8]（输入 /tasks 查看全部会话）[/]")
                return True
            present_session(target)
            return True
        console.print("[#eab308]用法: /tasks · /task <编号> · /task new [问题] · /task close <编号>[/]")
        return True

    if low == "/bg" or low.startswith(("/bg ", "/bg\t")):
        prompt_body = user_in[len("/bg") :].strip()
        if not prompt_body:
            console.print("[#eab308]用法: /bg <问题> — 在新会话后台并行执行，不阻塞当前输入[/]")
            return True
        outgoing = _consume_queued_attachments(prompt_body, queued_attachments, console)
        prepared = prepare_prompt(outgoing)
        new_sess = task_manager.create_session(switch=False)
        if new_sess is None:
            console.print("[#eab308]已达到并发会话上限，请先关闭一个空闲会话。[/]")
            return True
        task_manager.start_turn(new_sess, prepared, attached=False)
        console.print(
            f"[#22c55e]已在后台启动会话 #{new_sess.index}[/] [#94a3b8]（{new_sess.session_key}）。"
            f"输入 /task {new_sess.index} 随时切入查看，/tasks 查看全部任务。[/]"
        )
        return True

    if low == "/new" or low.startswith(("/new ", "/new\t")):
        rest = user_in[len("/new") :].strip()
        active = task_manager.active_session
        if active.is_running:
            prev_idx = active.index
            new_sess = task_manager.create_session(switch=True)
            if new_sess is None:
                console.print("[#eab308]已达到并发会话上限，请先关闭一个空闲会话。[/]")
                return True
            _sync_client_session_header(client, new_sess.session_key)
            console.print(
                f"[#38bdf8]已新开并发会话 #{new_sess.index}[/] "
                f"[#94a3b8]（原会话 #{prev_idx} 仍在后台继续执行；输入 /task {prev_idx} 随时切回）[/]"
            )
            if rest:
                outgoing = _consume_queued_attachments(rest, queued_attachments, console)
                send_turn(outgoing)
            return True
        active.title = active.session_key or "主会话"
        active.turn_count = 0
        active.conversation_id = ""
        active.conversation_url = ""
        active.transcript.clear()
        send_turn(user_in)
        return True

    return False


def _sync_sessions_meta_from_bridge(
    client: httpx.Client,
    base_url: str,
    task_manager: TuiTaskManager,
    state_data: Optional[Dict[str, Any]] = None,
    *,
    fetch_slots: bool = False,
    drop_stale_primary: bool = True,
) -> None:
    """Reconcile TUI sessions strictly with live Bridge /api/state and /api/slots."""
    st = state_data
    if st is None:
        try:
            st = fetch_state(client, base_url)
        except Exception:
            st = None
    ext: Optional[Dict[str, Any]] = None
    if isinstance(st, dict) and st.get("ok") and isinstance(st.get("extension"), dict):
        ext = st.get("extension")

    slots_list: Optional[List[Dict[str, Any]]] = None
    has_secondary = any(bool(s.session_key) for s in task_manager.list_sessions())
    if fetch_slots or has_secondary or len(task_manager.sessions) > 1:
        try:
            r = client.get(f"{base_url}/api/slots", timeout=2.5)
            if r.status_code == 200:
                raw_slots = (r.json() or {}).get("slots")
                if isinstance(raw_slots, list):
                    slots_list = [s for s in raw_slots if isinstance(s, dict)]
        except Exception:
            slots_list = None

    reconcile_fn = getattr(task_manager, "reconcile_with_bridge", None)
    if callable(reconcile_fn):
        reconcile_fn(
            slots_list,
            primary_ext=ext,
            drop_stale_primary=drop_stale_primary,
        )
        return
    primary = task_manager.get_session(1)
    if primary is not None and not getattr(primary, "session_key", "") and isinstance(ext, dict):
        cid = str(ext.get("conversation_id") or "").strip()
        url = str(ext.get("url") or "").strip()
        if cid:
            primary.conversation_id = cid
        if url.startswith("https://gemini.google.com/"):
            primary.conversation_url = url


def _sync_session_from_web(
    client: httpx.Client,
    base_url: str,
    task_manager: TuiTaskManager,
    sess: TuiTaskSession,
    *,
    open_if_closed: bool = False,
    timeout_s: float = 12.0,
) -> Optional[Dict[str, Any]]:
    """Pull live Web DOM/RPC turns & status for `sess` and apply strictly 1:1."""
    try:
        ok, data = _fetch_progress_report(
            client,
            base_url,
            "",
            full=True,
            exact=True,
            include_turns=True,
            open_if_closed=open_if_closed,
            session_key=sess.session_key,
            timeout_s=timeout_s,
        )
        if not ok or not isinstance(data, dict):
            return None
        if task_manager.apply_web_snapshot(sess, data):
            return data
    except Exception:
        return None
    return None


def _restore_sessions_on_bridge(
    client: httpx.Client,
    base_url: str,
    task_manager: TuiTaskManager,
) -> bool:
    """Best-effort restore saved Gemini Web conversation bindings on the bridge server."""
    restored_primary = False
    for sess in task_manager.list_sessions():
        if not (sess.conversation_id or sess.conversation_url):
            continue
        payload = {
            "session_key": sess.session_key,
            "conversation_id": sess.conversation_id,
            "conversation_url": sess.conversation_url,
            "conversation_title": sess.title,
            "turn_count": sess.turn_count,
        }
        timeout_s = 12.0 if not sess.session_key else 3.0
        try:
            r = client.post(f"{base_url}/api/slots/restore", json=payload, timeout=timeout_s)
            if r.status_code == 200 and not sess.session_key and (r.json() or {}).get("restored"):
                restored_primary = True
        except Exception:
            continue
    return restored_primary


_WEB_PHASE_LABELS = {
    "completed": "已完成",
    "done": "已完成",
    "idle": "空闲",
    "empty": "空白新对话",
    "thinking": "思考中",
    "generating": "生成中",
    "tool_call": "工具调用中",
    "waiting_approval": "等待确认",
    "waiting_response": "等待回复",
    "loading": "加载中",
    "error": "页面错误",
}


def _render_restored_transcript(
    console: Console,
    sess: TuiTaskSession,
    *,
    max_turns: Optional[int] = None,
    is_startup: bool = False,
    other_sessions: Optional[list[TuiTaskSession]] = None,
    web_report: Optional[Dict[str, Any]] = None,
    is_sync: bool = False,
) -> None:
    """Visually render a session's conversation state (1:1 from Web when synced, or restored snapshot)."""
    total_sessions = 1 + len(other_sessions or [])
    web_synced = isinstance(web_report, dict) and bool(web_report.get("ok"))
    phase = str((web_report or {}).get("phase") or sess.web_phase or "").strip()
    phase_lbl = _WEB_PHASE_LABELS.get(phase, phase) if phase else ""
    conv_meta = (web_report or {}).get("conversation") if isinstance((web_report or {}).get("conversation"), dict) else {}
    dom_meta = (web_report or {}).get("dom") if isinstance((web_report or {}).get("dom"), dict) else {}

    meta_bits: list[str] = []
    if web_synced and phase_lbl:
        meta_bits.append(f"网页状态: {phase_lbl}")
    if conv_meta.get("active_model"):
        meta_bits.append(str(conv_meta["active_model"]))
    if conv_meta.get("chat_mode"):
        meta_bits.append(str(conv_meta["chat_mode"]))
    if sess.turn_count > 0 or web_synced:
        meta_bits.append(f"共 {sess.turn_count} 轮")
    meta_suffix = (" · " + " · ".join(meta_bits)) if meta_bits else ""

    if is_sync:
        console.print(
            Rule(
                f"[bold #38bdf8]已 1:1 同步网页端会话[/] [#94a3b8]#{sess.index} · {rich_escape(str(sess.title))}{rich_escape(meta_suffix)}[/]",
                style="#334155",
                align="left",
            )
        )
    elif is_startup:
        sess_note = f" · 共 {total_sessions} 个会话" if total_sessions > 1 else ""
        sync_tag = " · 已同步网页" if web_synced else ""
        console.print(
            Rule(
                f"[bold #38bdf8]已恢复上次退出时的会话窗口[/] [#94a3b8]#{sess.index} · {rich_escape(str(sess.title))}{rich_escape(sess_note)}{rich_escape(meta_suffix)}{rich_escape(sync_tag)}[/]",
                style="#334155",
                align="left",
            )
        )
        if other_sessions:
            others_txt = " · ".join(f"#{s.index} {s.title}" for s in other_sessions)
            console.print(f"  [#64748b]其他会话:[/] [#94a3b8]{rich_escape(others_txt)}[/] [#64748b](/tasks 查看 · /task <编号> 切换)[/]")
    else:
        src_lbl = "网页实时同步" if web_synced else "恢复上次记录"
        console.print(
            Rule(
                f"[bold #38bdf8]已切换到会话 #{sess.index}[/] [#94a3b8]{rich_escape(str(sess.title))} · {rich_escape(src_lbl)}{rich_escape(meta_suffix)}[/]",
                style="#334155",
                align="left",
            )
        )

    entries = sess.transcript if max_turns is None else sess.transcript[-max_turns:]
    if not entries:
        if web_synced:
            if phase == "empty":
                console.print("[#64748b]当前网页端为空白新对话（0 轮）。[/]")
            elif phase in {"thinking", "generating", "tool_call", "waiting_approval", "waiting_response", "loading"}:
                console.print(f"[bold #eab308]● 网页端正在进行中（{phase_lbl}）...[/]")
            elif dom_meta.get("page_error"):
                console.print(f"[bold #ef4444]网页端错误:[/] {rich_escape(str(dom_meta['page_error']))}")
        console.print()
        return

    omitted = len(sess.transcript) - len(entries)
    if omitted > 0:
        console.print(f"[#64748b]... 已省略更早的 {omitted} 轮对话（完整记录保留在网页端）[/]")

    for idx, entry in enumerate(entries):
        if idx > 0:
            console.print(Rule(style="#1e293b"))
        prompt_txt = str(entry.get("prompt") or "").strip()
        if prompt_txt:
            console.print(Text.assemble(("❯ ", "bold #60a5fa"), (prompt_txt, "bold #f8fafc")))
            console.print()
        steps = entry.get("thought_steps") or []
        thought_hdr = str(entry.get("thought_header") or "").strip()
        elapsed_s = int(entry.get("elapsed_s") or 0)
        if steps:
            if elapsed_s > 0:
                console.print(
                    f"[bold #60a5fa]✦[/] [italic #94a3b8]Thought for {elapsed_s}s · {len(steps)} steps[/] [#64748b](Ctrl+T 查看)[/]"
                )
            elif thought_hdr:
                console.print(f"[bold #60a5fa]✦[/] [italic #94a3b8]{rich_escape(thought_hdr)} · {len(steps)} steps[/]")
            else:
                console.print(f"[bold #60a5fa]✦[/] [italic #94a3b8]Thought · {len(steps)} steps[/]")
        elif thought_hdr:
            console.print(f"[bold #60a5fa]✦[/] [italic #94a3b8]{rich_escape(thought_hdr)}[/]")
        tool_cards = entry.get("tool_cards") or []
        for tc in tool_cards:
            console.print(f"[#64748b]  ⚙[/] [#94a3b8]{rich_escape(str(tc))}[/]")
        status = str(entry.get("status") or "done")
        if status == "error":
            err_txt = str(entry.get("error") or "Task failed")
            console.print(f"[bold #f87171]{rich_escape(err_txt)}[/]")
        else:
            ans_md = str(entry.get("answer") or "")
            if ans_md.strip():
                if re.match(r"^(?:Thinking(?:\s+it\s+through)?[….]*|Finished\s+thinking)\b", ans_md.strip(), re.IGNORECASE):
                    fmt_steps = format_thought_steps(ans_md)
                    if fmt_steps:
                        for s_idx, s_txt in enumerate(fmt_steps, 1):
                            style_s = "#7dd3fc" if s_txt.startswith("⚙ ") else "italic #94a3b8"
                            console.print(Text.assemble(("│ ", "#475569"), (f"{s_idx:2d}. ", "#64748b"), (s_txt, style_s)))
                    else:
                        for styled_ln in _render_answer_lines_ansi(ans_md):
                            console.print(Text.from_ansi(styled_ln))
                else:
                    for styled_ln in _render_answer_lines_ansi(ans_md):
                        console.print(Text.from_ansi(styled_ln))
            elif status == "cancelled":
                console.print("[#eab308][本轮已中断][/]")
            elif status in {"thinking", "generating", "tool_call", "waiting_approval", "waiting_response", "running"}:
                t_lbl = _WEB_PHASE_LABELS.get(status, status)
                console.print(f"[bold #eab308][网页端{t_lbl}...][/]")
            else:
                gen_files = entry.get("generated_files") or []
                has_imgs = int(entry.get("has_images") or 0)
                if not gen_files and has_imgs <= 0:
                    console.print("[#64748b](empty response)[/]")
        gen_files = entry.get("generated_files") or []
        if gen_files:
            names = "、".join(str(f.get("filename") or "file") for f in gen_files if isinstance(f, dict))
            if names:
                console.print(f"[#38bdf8]📎 生成文件: {rich_escape(names)}[/] [#94a3b8]（输入 /download 下载）[/]")
        has_imgs = int(entry.get("has_images") or 0)
        if has_imgs > 0:
            console.print(f"[#38bdf8]🖼 包含 {has_imgs} 张图片[/]")
        console.print()

    if web_synced:
        conf_cards = dom_meta.get("confirmation_cards") or []
        if phase == "waiting_approval":
            for card in conf_cards:
                console.print(f"[bold #f97316]⚠ 网页端等待确认:[/] {rich_escape(str(card))}")
        if dom_meta.get("page_error"):
            console.print(f"[bold #f87171]网页端错误:[/] {rich_escape(str(dom_meta['page_error']))}")
        if web_report.get("is_generating"):
            console.print(
                f"[bold #fbbf24]● 网页端仍在生成中（{phase_lbl or phase}），输入 /sync 或 /progress 刷新最新状态[/]"
            )


_SHUTDOWN_DONE = False
_CTRL_HANDLER_REF = None


def shutdown_all_processes() -> None:
    """Stop bridge daemon and dedicated Gemini browser processes when CLI exits or window closes."""
    global _SHUTDOWN_DONE
    if _SHUTDOWN_DONE:
        return
    _SHUTDOWN_DONE = True
    from bridge import wsl_proc

    if sys.platform == "darwin":
        stop_script = PROJECT_ROOT / "scripts" / "mac" / "stop-all.sh"
        if not stop_script.exists():
            return
        try:
            subprocess.run(
                ["bash", str(stop_script)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=6,
            )
        except Exception:
            pass
        return

    if wsl_proc.is_wsl():
        stop_script = PROJECT_ROOT / "scripts" / "wsl" / "stop-all.sh"
        if not stop_script.exists():
            return
        try:
            subprocess.run(
                ["bash", str(stop_script)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
        except Exception:
            pass
        return

    if os.name != "nt":
        return

    stop_script = PROJECT_ROOT / "scripts" / "Stop-All.ps1"
    if not stop_script.exists():
        return
    try:
        kwargs: Dict[str, Any] = {
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "timeout": 6,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(stop_script)],
            **kwargs,
        )
    except Exception:
        pass


def install_close_hook() -> None:
    """Ensure closing the terminal window (Win32 close event or POSIX SIGHUP/SIGTERM) stops background processes."""
    global _CTRL_HANDLER_REF
    atexit.register(shutdown_all_processes)
    if os.name == "nt":
        try:
            HandlerRoutine = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_uint)

            def _handler(ctrl_type: int) -> bool:
                # 2=CTRL_CLOSE_EVENT, 5=CTRL_LOGOFF_EVENT, 6=CTRL_SHUTDOWN_EVENT
                if ctrl_type in (2, 5, 6):
                    shutdown_all_processes()
                    return False
                return False

            _CTRL_HANDLER_REF = HandlerRoutine(_handler)
            ctypes.windll.kernel32.SetConsoleCtrlHandler(_CTRL_HANDLER_REF, True)
        except Exception:
            pass
        return

    def _posix_signal_handler(signum: int, _frame: Any) -> None:
        shutdown_all_processes()
        raise SystemExit(0)

    for sig_name in ("SIGHUP", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _posix_signal_handler)
            except Exception:
                pass


# Backward-compatible alias
install_windows_close_hook = install_close_hook


def launch_companion_ui(console: Console, base_url: Optional[str] = None) -> None:
    resolved_url = base_url or load_connection()[0]
    if sys.platform == "darwin":
        script = PROJECT_ROOT / "scripts" / "mac" / "open-companion.sh"
        try:
            if script.exists():
                subprocess.Popen(
                    ["bash", str(script)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            else:
                subprocess.Popen(
                    ["open", resolved_url],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            console.print(f"[#22c55e]已唤起伴生小窗 ({resolved_url})[/]")
        except Exception as exc:
            console.print(f"[bold #ef4444]唤起伴生小窗失败:[/] {rich_escape(str(exc))}")
        return

    from bridge import wsl_proc

    if wsl_proc.is_wsl():
        script = PROJECT_ROOT / "scripts" / "wsl" / "open-companion.sh"
        try:
            if script.exists():
                subprocess.Popen(
                    ["bash", str(script)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            else:
                from urllib.parse import urlsplit
                parsed_u = urlsplit(resolved_url)
                if parsed_u.scheme not in {"http", "https"} or not parsed_u.hostname or any(
                    ch in resolved_url for ch in '&|<>^%!"\r\n\t '
                ):
                    raise ValueError(f"Refusing to open unsafe URL: {resolved_url!r}")
                cmd_exe = wsl_proc.find_cmd_exe()
                if not cmd_exe:
                    raise FileNotFoundError("cmd.exe not found")
                popen_kw: Dict[str, Any] = {
                    "stdout": subprocess.DEVNULL,
                    "stderr": subprocess.DEVNULL,
                    "start_new_session": True,
                }
                if Path("/mnt/c").is_dir():
                    popen_kw["cwd"] = "/mnt/c"
                subprocess.Popen([cmd_exe, "/c", "start", "", resolved_url], **popen_kw)
            console.print(f"[#22c55e]已唤起伴生小窗 ({resolved_url})[/]")
        except Exception as exc:
            console.print(f"[bold #ef4444]唤起伴生小窗失败:[/] {rich_escape(str(exc))}\n[#94a3b8]手动打开 {rich_escape(str(resolved_url))}[/]")
        return

    if os.name != "nt":
        try:
            subprocess.Popen(
                ["xdg-open", resolved_url],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            console.print(f"[#22c55e]已唤起伴生小窗 ({resolved_url})[/]")
        except Exception as exc:
            console.print(f"[bold #ef4444]唤起伴生小窗失败:[/] {rich_escape(str(exc))}\n[#94a3b8]手动打开 {rich_escape(str(resolved_url))}[/]")
        return

    script = PROJECT_ROOT / "scripts" / "Open-Companion.ps1"
    if not script.exists():
        console.print("[bold #ef4444]找不到 Open-Companion.ps1[/]")
        return
    try:
        kwargs: Dict[str, Any] = {
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        else:
            kwargs["start_new_session"] = True
        subprocess.Popen(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
            **kwargs,
        )
        console.print(f"[#22c55e]已唤起伴生小窗 ({resolved_url})[/]")
    except Exception as exc:
        console.print(f"[bold #ef4444]唤起伴生小窗失败:[/] {rich_escape(str(exc))}")


def toggle_browser_window(console: Console, client: httpx.Client, base_url: str, action: str = "toggle") -> None:
    try:
        r = client.post(f"{base_url}/api/browser/visibility", json={"action": action}, timeout=12.0)
        data = r.json() if r.status_code == 200 else {}
        if data.get("ok"):
            if data.get("hidden") is True:
                console.print("[#94a3b8]已将 Gemini 网页窗口隐藏到后台[/]")
            else:
                console.print("[#60a5fa]已将后台 Gemini 网页窗口显示到桌面[/]")
        else:
            err = str(data.get("error") or "").strip()
            if err:
                console.print(f"[#eab308]{rich_escape(str(err))}[/]")
            else:
                console.print("[#eab308]未找到可切换的专用 Gemini 浏览器窗口[/]")
    except Exception as exc:
        console.print(f"[bold #ef4444]切换网页窗口失败:[/] {rich_escape(str(exc))}")


def _is_shift_pressed_win32() -> bool:
    """Return True if Shift is currently held on Windows (enables Shift+Enter newline in terminals)."""
    if sys.platform != "win32":
        return False
    try:
        return bool(ctypes.windll.user32.GetAsyncKeyState(0x10) & 0x8000)
    except Exception:
        return False


def is_tty_foreground(stream: Any = None) -> bool:
    """Return True if this process belongs to the foreground process group of its TTY."""
    if os.name != "posix":
        return True
    target = sys.stdin if stream is None else stream
    try:
        if not target.isatty():
            return True
        fd = target.fileno()
        return os.tcgetpgrp(fd) == os.getpgrp()
    except OSError:
        return True


def is_orphaned_background_cli(*, initial_ppid: int, current_ppid: int, is_foreground: bool) -> bool:
    """Return True when this CLI lost its parent and no longer owns the foreground TTY."""
    return (not is_foreground) and (current_ppid != initial_ppid)


def _is_cli_cmdline(argv: list[str]) -> bool:
    if not argv:
        return False
    for idx, arg in enumerate(argv):
        if arg == "-m" and idx + 1 < len(argv) and argv[idx + 1] == "bridge.cli":
            return True
        norm = arg.replace("\\", "/")
        if norm.endswith("/bridge/cli.py") or norm == "bridge/cli.py":
            return True
    return False


def find_stale_tty_cli_pids(
    tty_path: str,
    *,
    self_pid: int,
    fg_pgid: int,
    uid: Optional[int] = None,
    proc_root: Path = Path("/proc"),
) -> list[int]:
    """Find other `bridge.cli` processes stuck in a background pgrp on the exact same TTY.

    Such orphaned CLIs wake up every `refresh_interval` and paint stale `prompt_toolkit`
    bottom-toolbar diffs straight into the middle of the active terminal screen.
    """
    if not tty_path or not proc_root.is_dir():
        return []
    stale: list[int] = []
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return []
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == self_pid:
            continue
        try:
            if uid is not None and entry.stat().st_uid != uid:
                continue
            raw_cmd = (entry / "cmdline").read_bytes()
            argv = [part.decode("utf-8", errors="ignore") for part in raw_cmd.split(b"\x00") if part]
            if not _is_cli_cmdline(argv):
                continue
            same_tty = False
            for fd_name in ("1", "0"):
                try:
                    if os.readlink(entry / "fd" / fd_name) == tty_path:
                        same_tty = True
                        break
                except OSError:
                    continue
            if not same_tty:
                continue
            stat_text = (entry / "stat").read_text(encoding="utf-8", errors="ignore")
            rparen = stat_text.rfind(")")
            if rparen == -1:
                continue
            fields = stat_text[rparen + 1 :].split()
            if len(fields) < 3:
                continue
            pgrp = int(fields[2])
            if pgrp != fg_pgid:
                stale.append(pid)
        except (OSError, ValueError):
            continue
    return stale


def reap_stale_tty_clis() -> list[int]:
    """Kill stale orphaned `bridge.cli` instances still attached to the current TTY.

    Uses SIGKILL intentionally: an older orphaned CLI's SIGTERM handler invokes
    `shutdown_all_processes()`, which would tear down the bridge & browser owned
    by the newly started foreground CLI.
    """
    if os.name != "posix" or not sys.platform.startswith("linux"):
        return []
    try:
        if not sys.stdin.isatty():
            return []
        fd = sys.stdin.fileno()
        tty_path = os.ttyname(fd)
        fg_pgid = os.tcgetpgrp(fd)
        uid = os.getuid()
    except OSError:
        return []
    stale = find_stale_tty_cli_pids(
        tty_path,
        self_pid=os.getpid(),
        fg_pgid=fg_pgid,
        uid=uid,
    )
    killed: list[int] = []
    for pid in stale:
        try:
            os.kill(pid, signal.SIGKILL)
            killed.append(pid)
        except OSError:
            continue
    return killed


def run_tui(
    client: httpx.Client,
    base_url: str,
    token: str,
    *,
    session_key: str = "",
    fresh: bool = False,
    workspace_path: Optional[Path] = None,
) -> int:
    reap_stale_tty_clis()
    # This view replays the whole conversation from the live Web state after a switch, so the
    # server should not also print a "last reply" summary for the same turn.
    client.headers["X-Bridge-Full-Prompt"] = "0"
    if not session_key:
        install_windows_close_hook()
    initial_ppid = os.getppid()
    console = Console()
    sys.stdout.write("\033[3J\033[2J\033[H")
    sys.stdout.flush()
    HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)

    ws_state_path = workspace_path or workspace_state_path(PROJECT_ROOT, session_key)
    save_lock = threading.Lock()
    queued_attachments: list[str] = []
    state_cache: Dict[str, Any] = {"data": fetch_state(client, base_url), "ts": time.monotonic()}
    last_trace: Dict[str, Any] = {"steps": [], "elapsed_s": 0}
    turn_history: list[Dict[str, Any]] = []
    trace_mode = "collapsed"  # collapsed (agy rolling) | expanded | hidden
    print_banner(console, base_url, state_cache["data"])
    _cfg = (state_cache["data"] or {}).get("config") if isinstance(state_cache["data"], dict) else None
    start_background_update_check(PROJECT_ROOT, current_version=CLI_VERSION, config=_cfg)
    max_slots_cfg = int(((_cfg or {}).get("pool") or {}).get("max_slots") or 3)

    def _save_workspace(*, fetch_remote: bool = False) -> None:
        with save_lock:
            if fetch_remote:
                _sync_sessions_meta_from_bridge(client, base_url, task_manager)
            else:
                _sync_sessions_meta_from_bridge(client, base_url, task_manager, state_data=state_cache.get("data"))
            save_workspace_state(
                ws_state_path,
                task_snapshot=task_manager.to_snapshot(),
                trace_mode=trace_mode,
                queued_attachments=list(queued_attachments),
                turn_history=list(turn_history),
            )

    def _record_job_transcript(sess: TuiTaskSession, job: TurnJob, thought_steps: Optional[list[str]] = None) -> None:
        with job.cond:
            if job.transcript_recorded:
                return
            job.transcript_recorded = True
        steps = list(thought_steps or [])
        if not steps and job.thought_text:
            tmp_r = _StreamRenderer(expand_thoughts=False)
            for kind, txt in job.events:
                if kind == "thought":
                    tmp_r.record_thought(txt)
            steps = list(tmp_r.thought_steps)
        task_manager.record_turn(
            sess,
            prompt=job.prompt,
            answer=job.answer_text,
            thought_steps=steps,
            elapsed_s=job.elapsed_s,
            status=job.status if job.status in {"done", "error", "cancelled"} else "done",
            error=job.error,
        )

    def _on_bg_job_finished(sess: TuiTaskSession, job: TurnJob) -> None:
        if not job.attached:
            _record_job_transcript(sess, job)
            _save_workspace(fetch_remote=False)

    task_manager = TuiTaskManager(
        base_url=base_url,
        token=token,
        primary_session_key=session_key,
        max_sessions=max_slots_cfg,
        on_job_finished=_on_bg_job_finished,
    )

    displayed_restored_sessions: set[int] = set()
    if not fresh:
        saved_ws = load_workspace_state(ws_state_path)
        restored_ok = bool(saved_ws and task_manager.restore_from_snapshot(saved_ws["tasks"]))
        if restored_ok and saved_ws:
            trace_mode = saved_ws["trace_mode"]
            turn_history.extend(saved_ws["turn_history"])
            queued_attachments.extend(saved_ws["queued_attachments"])
            if (state_cache.get("data") or {}).get("ok"):
                if _restore_sessions_on_bridge(client, base_url, task_manager):
                    state_cache["data"] = fetch_state(client, base_url)
                    state_cache["ts"] = time.monotonic()
        if (state_cache.get("data") or {}).get("ok"):
            _sync_sessions_meta_from_bridge(
                client,
                base_url,
                task_manager,
                state_data=state_cache.get("data"),
                fetch_slots=True,
                drop_stale_primary=True,
            )
            active_restored = task_manager.active_session
            web_rep = _sync_session_from_web(
                client,
                base_url,
                task_manager,
                active_restored,
                open_if_closed=False,
            )
        else:
            active_restored = task_manager.active_session
            web_rep = None
        others = [s for s in task_manager.list_sessions() if s.index != active_restored.index]
        if restored_ok and (active_restored.transcript or others or web_rep is not None):
            _render_restored_transcript(
                console,
                active_restored,
                is_startup=True,
                other_sessions=others,
                web_report=web_rep,
            )
            displayed_restored_sessions.add(active_restored.index)
        elif (not restored_ok) and web_rep is not None and (active_restored.transcript or web_rep.get("is_generating")):
            _render_restored_transcript(
                console,
                active_restored,
                is_sync=True,
                other_sessions=others,
                web_report=web_rep,
            )
            displayed_restored_sessions.add(active_restored.index)

    _sync_client_session_header(client, task_manager.active_session.session_key)

    def _atexit_save() -> None:
        _save_workspace(fetch_remote=False)

    atexit.register(_atexit_save)

    pt_style = PTStyle.from_dict(
        {
            "prompt": "bold #60a5fa",
            "attach": "#7dd3fc",
            "task": "#38bdf8",
            "bottom-toolbar": "noreverse bg:#0f172a #94a3b8",
            "bottom-toolbar.text": "noreverse bg:#0f172a #94a3b8",
            "completion-menu": "noreverse bg:#0f172a #e2e8f0",
            "completion-menu.completion": "noreverse bg:#1e293b #e2e8f0",
            "completion-menu.completion.current": "noreverse bg:#1d4ed8 #f8fafc bold",
            "completion-menu.meta.completion": "noreverse bg:#0f172a #94a3b8",
            "completion-menu.meta.completion.current": "noreverse bg:#1e40af #e2e8f0",
            "scrollbar.background": "bg:#0f172a",
            "scrollbar.button": "bg:#334155",
        }
    )

    kb = KeyBindings()

    @kb.add("enter")
    def _accept(event) -> None:
        buf = event.current_buffer
        if _is_shift_pressed_win32():
            buf.insert_text("\n")
            return
        if buf.complete_state:
            comp = buf.complete_state.current_completion
            if comp is not None:
                buf.apply_completion(comp)
                return
            # If user typed a partial slash command like "/usa" and hit Enter directly,
            # auto-complete when there is a single unambiguous match (e.g. "/usage")!
            if buf.text.strip().startswith("/") and len(buf.complete_state.completions) == 1:
                buf.apply_completion(buf.complete_state.completions[0])
                buf.validate_and_handle()
                return
        buf.validate_and_handle()

    @kb.add("escape", "enter")
    @kb.add("c-j")
    @kb.add("escape", "[", "1", "3", ";", "2", "u")  # CSI-u Shift+Enter (modern terminals)
    def _newline(event) -> None:
        event.current_buffer.insert_text("\n")

    @kb.add("c-t", eager=True)
    def _open_trace_overlay(event) -> None:
        if not any(t.get("steps") for t in turn_history):
            run_in_terminal(lambda: console.print("[#64748b]当前暂无可查看的思考轨迹。[/]"))
            return
        run_in_terminal(lambda: show_trace_overlay(turn_history))

    @kb.add("f2", eager=True)
    @kb.add("c-o", eager=True)
    @kb.add("escape", "t", eager=True)
    def _cycle_trace_mode(event) -> None:
        nonlocal trace_mode
        order = ["collapsed", "hidden", "expanded"]
        trace_mode = order[(order.index(trace_mode) + 1) % len(order)]
        labels = {
            "collapsed": "[#94a3b8]思考轨迹模式：agy 单行折叠滚动 (F2 切换)[/]",
            "hidden": "[#94a3b8]思考轨迹模式：已隐藏，仅输出正文 (F2 切换)[/]",
            "expanded": "[#60a5fa]思考轨迹模式：默认全部展开 (F2 切换)[/]",
        }
        msg = labels[trace_mode]
        _save_workspace(fetch_remote=False)
        run_in_terminal(lambda: console.print(msg))

    reserved_cmds = tuple(c.split(" ", 1)[0] for c, _ in SLASH_COMMANDS)
    feature_router = FeatureRouter(
        project_root=PROJECT_ROOT,
        cwd=Path.cwd(),
        reserved_commands=reserved_cmds,
    )

    def _record_trace_history(prompt_for_trace: str) -> None:
        if last_trace.get("steps"):
            turn_history.append(
                {
                    "turn_no": len(turn_history) + 1,
                    "prompt": last_trace.get("prompt") or prompt_for_trace,
                    "steps": list(last_trace["steps"]),
                    "elapsed_s": int(last_trace.get("elapsed_s") or 1),
                }
            )

    def _send_turn(prompt_text: str) -> Tuple[int, str]:
        active = task_manager.active_session
        if active.is_running:
            console.print(
                f"[#eab308]会话 #{active.index} 仍在后台运行中。[/]"
                f"输入 [bold #7dd3fc]/new {prompt_text[:20]}[/] 在新会话并行执行，"
                f"或 [bold #7dd3fc]/task {active.index}[/] 切回查看。"
            )
            return 1, ""
        prepared = feature_router.preprocess_prompt(
            prompt_text,
            console,
            expand_mentions=not isinstance(prompt_text, UnexpandedPrompt),
        )
        console.print()
        job = task_manager.start_turn(active, prepared, attached=True)
        outcome, ans_md = attach_job_live(
            console,
            task_manager,
            active,
            job,
            trace_mode=trace_mode,
            last_trace_store=last_trace,
            state_cache=state_cache,
        )
        low_cmd = (prompt_text or "").strip().lower()
        cmd_head = low_cmd.split(None, 1)[0] if low_cmd else ""
        is_history_switch = cmd_head in {"/history", "/chats", "/resume"} and len(low_cmd.split(None, 1)) > 1
        is_control_cmd = cmd_head in {
            "/history", "/chats", "/resume", "/models", "/model",
            "/thinking", "/mode", "/usage", "/download", "/files",
        }
        if outcome == "done":
            if not is_control_cmd:
                _record_trace_history(prepared)
                _record_job_transcript(active, job, thought_steps=list(last_trace.get("steps") or []))
        elif outcome in {"error", "cancelled"}:
            if not is_control_cmd:
                _record_job_transcript(active, job)
        console.print()
        state_cache["ts"] = 0.0
        if outcome in {"done", "error", "cancelled"}:
            web_rep = _sync_session_from_web(
                client,
                base_url,
                task_manager,
                active,
                open_if_closed=False,
            )
            if is_history_switch and web_rep is not None:
                _render_restored_transcript(
                    console,
                    active,
                    is_sync=True,
                    web_report=web_rep,
                )
        _save_workspace(fetch_remote=(outcome == "done"))
        rc = (
            0 if outcome == "done"
            else FeatureRouter.DETACHED_RC if outcome == "detached"
            else 130 if outcome == "cancelled"
            else 1
        )
        return rc, ans_md

    def _present_session_on_switch(target: TuiTaskSession) -> None:
        _sync_client_session_header(client, target.session_key)
        state_cache["ts"] = 0.0
        job = target.current_job
        if target.is_running and job is not None:
            displayed_restored_sessions.add(target.index)
            console.print(
                f"[#38bdf8]已切回运行中的会话 #{target.index}[/] "
                f"[#94a3b8]（{target.title} · 已运行 {job.elapsed_s}s，按 Ctrl+B 再次切后台 · Ctrl+C 中断）[/]"
            )
            console.print()
            outcome, _ = attach_job_live(
                console,
                task_manager,
                target,
                job,
                trace_mode=trace_mode,
                last_trace_store=last_trace,
                state_cache=state_cache,
            )
            if outcome == "done":
                _record_trace_history(job.prompt)
                _record_job_transcript(target, job, thought_steps=list(last_trace.get("steps") or []))
            elif outcome in {"error", "cancelled"}:
                _record_job_transcript(target, job)
            console.print()
            state_cache["ts"] = 0.0
            _save_workspace(fetch_remote=(outcome == "done"))
            return
        if target.has_unseen_result and job is not None:
            displayed_restored_sessions.add(target.index)
            with job.cond:
                job.unseen_done = False
            if job.status == "error":
                _record_job_transcript(target, job)
                console.print(
                    f"[bold #ef4444]会话 #{target.index} 后台任务失败[/] [#94a3b8]（耗时 {job.elapsed_s}s）:[/] {job.error}"
                )
                _save_workspace(fetch_remote=False)
                return
            console.print(
                f"[#22c55e]── 会话 #{target.index} 后台任务已完成（耗时 {job.elapsed_s}s）──[/]"
            )
            thought_txt = job.thought_text
            ans_md = job.answer_text
            steps_out: list[str] = []
            if thought_txt:
                tmp_r = _StreamRenderer(expand_thoughts=False)
                for kind, txt in job.events:
                    if kind == "thought":
                        tmp_r.record_thought(txt)
                if tmp_r.thought_steps:
                    steps_out = list(tmp_r.thought_steps)
                    last_trace["prompt"] = job.prompt
                    last_trace["answer"] = ans_md
                    last_trace["steps"] = steps_out
                    last_trace["elapsed_s"] = max(1, job.elapsed_s)
                    _record_trace_history(job.prompt)
                    console.print(
                        f"[#94a3b8]✦ Thought for {max(1, job.elapsed_s)}s · {len(steps_out)} steps (Ctrl+T 查看)[/]"
                    )
            _record_job_transcript(target, job, thought_steps=steps_out)
            if ans_md.strip():
                for styled_ln in _render_answer_lines_ansi(ans_md):
                    console.print(Text.from_ansi(styled_ln))
            else:
                console.print("[#64748b](empty response)[/]")
            console.print()
            _save_workspace(fetch_remote=True)
            return
        web_rep = _sync_session_from_web(
            client,
            base_url,
            task_manager,
            target,
            open_if_closed=False,
        )
        displayed_restored_sessions.add(target.index)
        if web_rep is not None:
            _render_restored_transcript(console, target, is_startup=False, web_report=web_rep)
            _save_workspace(fetch_remote=False)
            return
        if target.transcript:
            _render_restored_transcript(console, target, is_startup=False)
            _save_workspace(fetch_remote=False)
            return
        console.print(
            f"[#38bdf8]已切换到会话 #{target.index}[/] [bold]{target.title}[/] "
            f"[#94a3b8]（共 {target.turn_count} 轮，直接输入即可继续对话）[/]"
        )
        _save_workspace(fetch_remote=False)

    last_toolbar_html: list[HTML] = [HTML("")]

    def _current_task_badge() -> str:
        bg = task_manager.background_badge()
        if len(task_manager.sessions) > 1:
            return f"会话 #{task_manager.active_index}" + (f" · {bg}" if bg else "")
        return bg

    def _safe_bottom_toolbar() -> HTML:
        fg = is_tty_foreground(sys.stdin)
        if is_orphaned_background_cli(
            initial_ppid=initial_ppid,
            current_ppid=os.getppid(),
            is_foreground=fg,
        ):
            global _SHUTDOWN_DONE
            _SHUTDOWN_DONE = True
            os._exit(0)
        if not fg:
            return last_toolbar_html[0]
        rendered = build_bottom_toolbar(state_cache, client, base_url, task_badge=_current_task_badge())
        last_toolbar_html[0] = rendered
        return rendered

    session: PromptSession[str] = PromptSession(
        history=FileHistory(str(HISTORY_PATH)),
        completer=SlashCompleter(extra_provider=feature_router.extra_slash_entries),
        complete_while_typing=True,
        reserve_space_for_menu=10,
        style=pt_style,
        key_bindings=kb,
        bottom_toolbar=_safe_bottom_toolbar,
        refresh_interval=2.0,
    )

    def _prompt_message() -> list[tuple[str, str]]:
        parts: list[tuple[str, str]] = []
        bg = task_manager.background_badge()
        if len(task_manager.sessions) > 1 or bg:
            active = task_manager.active_session
            header = f"会话 #{active.index}"
            if bg:
                header += f" · 后台: {bg}"
            if active.is_running:
                header += " · /new 开新会话 · /task 切回"
            elif bg:
                header += " · /tasks 切换"
            parts.append(("class:task", header + "\n"))
        if queued_attachments:
            names = ", ".join(Path(p).name for p in queued_attachments)
            parts.append(("class:attach", f"待发送 {len(queued_attachments)} 个附件: {names}\n"))
        parts.append(("class:prompt", "❯ "))
        return parts

    def _remember_attachment(path: Path) -> None:
        text = str(path)
        if text not in queued_attachments:
            queued_attachments.append(text)

    while True:
        console.print(Rule(style="#1e293b"))
        try:
            user_in = session.prompt(_prompt_message).strip()
        except KeyboardInterrupt:
            continue
        except EOFError:
            _save_workspace(fetch_remote=True)
            atexit.unregister(_atexit_save)
            task_manager.cancel_all()
            console.print("[#64748b]Bye![/]")
            return 0

        if not user_in:
            continue
        try:
            low = user_in.lower()
            if low == "/attach" or low.startswith(("/attach ", "/attach\t", "/attach\n")):
                arg = user_in[len("/attach") :].strip()
                _handle_attach_command(arg, queued_attachments, console, _send_turn)
                _save_workspace(fetch_remote=False)
                continue
            dropped = line_is_only_attachments(user_in)
            if dropped:
                for path in dropped:
                    _remember_attachment(path)
                console.print(
                    f"[#22c55e]已加入下一条消息（共 {len(queued_attachments)} 个）。接下来输入问题并回车即发送。[/]"
                )
                _save_workspace(fetch_remote=False)
                continue
            if low in {"/exit", "/quit", "exit", "quit"}:
                _save_workspace(fetch_remote=True)
                atexit.unregister(_atexit_save)
                task_manager.cancel_all()
                if session_key:
                    console.print(f"[#64748b]已退出独立会话 ({session_key})，桥接与主浏览器保持运行。[/]")
                    return 0
                console.print("[#64748b]正在关闭桥接与后台浏览器进程...[/]")
                shutdown_all_processes()
                return 0
            if _handle_multitask_command(
                user_in,
                console=console,
                client=client,
                base_url=base_url,
                task_manager=task_manager,
                send_turn=_send_turn,
                present_session=_present_session_on_switch,
                prepare_prompt=lambda p: feature_router.preprocess_prompt(p, console),
                queued_attachments=queued_attachments,
            ):
                state_cache["ts"] = 0.0
                _save_workspace(fetch_remote=False)
                continue
            if low in {"/ui", "/panel", "/companion"}:
                launch_companion_ui(console)
                continue
            if low == "/trace" or low.startswith("/trace "):
                arg = low.split(" ", 1)[1].strip() if " " in low else ""
                if arg == "cycle":
                    order = ["collapsed", "hidden", "expanded"]
                    trace_mode = order[(order.index(trace_mode) + 1) % len(order)]
                    labels = {
                        "collapsed": "[#94a3b8]思考轨迹模式：agy 单行折叠滚动 (Ctrl+O 切换)[/]",
                        "hidden": "[#94a3b8]思考轨迹模式：已隐藏，仅输出正文 (Ctrl+O 切换)[/]",
                        "expanded": "[#60a5fa]思考轨迹模式：默认全部展开 (Ctrl+O 切换)[/]",
                    }
                    console.print(labels[trace_mode])
                elif arg == "on":
                    trace_mode = "expanded"
                    console.print("[#60a5fa]思考轨迹已切换为：默认全部展开[/]")
                elif arg in {"off", "collapse", "collapsed"}:
                    trace_mode = "collapsed"
                    console.print("[#94a3b8]思考轨迹已切换为：agy 折叠单行滚动（按 Ctrl+T 或 /trace 展开）[/]")
                elif arg in {"hide", "none", "mute"}:
                    trace_mode = "hidden"
                    console.print("[#94a3b8]已关闭思考轨迹显示（仅输出正文；随时可按 Ctrl+O 或 /trace off 恢复）[/]")
                else:
                    print_full_trace(console, last_trace["steps"], last_trace["elapsed_s"])
                _save_workspace(fetch_remote=False)
                continue
            if low in {"/browser", "/webwindow"} or low.startswith("/browser "):
                arg = low.split(" ", 1)[1].strip() if " " in low else "toggle"
                if arg not in {"show", "hide", "toggle"}:
                    arg = "toggle"
                toggle_browser_window(console, client, base_url, arg)
                continue
            if low == "/slots" or low.startswith("/slots "):
                arg = user_in[len("/slots") :].strip()
                parts = arg.split()
                if len(parts) == 2 and parts[0].lower() in {"close", "rm", "del"}:
                    sid = parts[1]
                    try:
                        from urllib.parse import quote
                        r = client.post(f"{base_url}/api/slots/{quote(sid, safe='')}/close", timeout=15.0)
                        data = r.json() if r.content else {}
                        if r.status_code == 200 and data.get("ok"):
                            console.print(f"[#22c55e]已关闭后台槽位:[/] {sid}")
                        else:
                            console.print(f"[bold #ef4444]关闭槽位失败:[/] {rich_escape(str(data.get('error') or r.text))}")
                    except Exception as exc:
                        console.print(f"[bold #ef4444]关闭槽位失败:[/] {rich_escape(str(exc))}")
                else:
                    try:
                        r = client.get(f"{base_url}/api/slots", timeout=8.0)
                        data = r.json() if r.status_code == 200 else {}
                        slots_list = data.get("slots") or []
                        tbl = Table(
                            title=f"[bold #7dd3fc]并发窗口槽位[/] [#64748b]({data.get('busy_count', 0)}/{data.get('active_count', 0)} 忙 · 上限 {data.get('max_slots', 3)})[/]",
                            box=box.SIMPLE_HEAD,
                            border_style="#334155",
                            header_style="bold #7dd3fc",
                            padding=(0, 1),
                        )
                        tbl.add_column("Slot", style="bold #60a5fa", no_wrap=True)
                        tbl.add_column("Session", style="#cbd5e1", no_wrap=True)
                        tbl.add_column("Status", no_wrap=True)
                        tbl.add_column("Turns", justify="right", style="#94a3b8")
                        tbl.add_column("Conversation", style="#e2e8f0")
                        for s in slots_list:
                            st_lbl = "[bold #eab308]● 运行中[/]" if s.get("busy") else "[#22c55e]● 空闲[/]"
                            tbl.add_row(
                                str(s.get("slot_id") or ""),
                                str(s.get("session_key") or "default"),
                                st_lbl,
                                str(s.get("turn_count") or 0),
                                str(s.get("conversation_title") or s.get("conversation_id") or "-"),
                            )
                        console.print(tbl)
                    except Exception as exc:
                        console.print(f"[bold #ef4444]获取槽位状态失败:[/] {rich_escape(str(exc))}")
                continue
            if low in {"/help", "help", "?"}:
                print_help(console)
                continue
            if low in {"/sync", "/refresh"}:
                state_cache["data"] = fetch_state(client, base_url)
                state_cache["ts"] = time.monotonic()
                _sync_sessions_meta_from_bridge(
                    client,
                    base_url,
                    task_manager,
                    state_data=state_cache.get("data"),
                    fetch_slots=True,
                    drop_stale_primary=True,
                )
                active_sess = task_manager.active_session
                _sync_client_session_header(client, active_sess.session_key)
                web_rep = _sync_session_from_web(
                    client,
                    base_url,
                    task_manager,
                    active_sess,
                    open_if_closed=False,
                )
                if web_rep is not None:
                    _render_restored_transcript(
                        console,
                        active_sess,
                        is_sync=True,
                        web_report=web_rep,
                    )
                else:
                    console.print("[#eab308]未能从网页端获取实时会话状态（请确认 Gemini 网页已连接并打开对应会话）。[/]")
                _save_workspace(fetch_remote=False)
                continue
            if low == "/clear":
                console.clear()
                task_manager.active_session.transcript.clear()
                state_cache["data"] = fetch_state(client, base_url)
                state_cache["ts"] = time.monotonic()
                print_banner(console, base_url, state_cache["data"])
                _save_workspace(fetch_remote=False)
                continue

            dl_dest = _parse_download_cli_command(user_in)
            if dl_dest is not None:
                target, dest_str, as_file = dl_dest
                try:
                    ok, msg, _ = _download_files_to_dest(client, base_url, target, dest_str, as_file=as_file)
                    if ok:
                        console.print(Markdown(msg))
                    else:
                        console.print(f"[bold #ef4444]下载失败:[/] {rich_escape(str(msg))}")
                except Exception as exc:
                    console.print(f"[bold #ef4444]下载失败:[/] {rich_escape(str(exc))}")
                state_cache["ts"] = 0.0
                continue

            prog_cmd = _parse_progress_cli_command(user_in)
            if prog_cmd is not None:
                target, full_flag = prog_cmd
                try:
                    ok, data = _fetch_progress_report(client, base_url, target, full=full_flag)
                    md = str(data.get("markdown") or data.get("error") or "")
                    border = "#22c55e" if ok else "#ef4444"
                    if md:
                        console.print(Panel(Markdown(md), title="[bold #60a5fa]Gemini Web 实时进度[/]", border_style=border, padding=(0, 1)))
                    else:
                        console.print(f"[bold #ef4444]获取进度失败:[/] {rich_escape(str(data.get('error') or 'Unknown error'))}")
                except Exception as exc:
                    console.print(f"[bold #ef4444]获取进度失败:[/] {rich_escape(str(exc))}")
                state_cache["ts"] = 0.0
                continue

            handled, expanded_prompt = feature_router.handle_command(
                user_in=user_in,
                console=console,
                client=client,
                base_url=base_url,
                send_turn=_send_turn,
                fetch_state=lambda: fetch_state(client, base_url),
            )
            if handled:
                if expanded_prompt:
                    _send_turn(expanded_prompt)
                else:
                    state_cache["ts"] = 0.0
                continue

            outgoing = user_in
            if queued_attachments:
                outgoing = compose_prompt_with_attachments(user_in, list(queued_attachments))
                console.print(
                    f"[#94a3b8]附带 {len(queued_attachments)} 个文件："
                    + "、".join(Path(p).name for p in queued_attachments)
                    + "[/]"
                )
                queued_attachments.clear()
            _send_turn(outgoing)
        except KeyboardInterrupt:
            state_cache["ts"] = 0.0
            console.print("\n[#eab308][已中断当前操作，输入 /exit 或按 Ctrl+D 退出][/]")
            continue


def _resolve_non_interactive_prompt(prompt_arg: Optional[str], stdin_is_tty: bool, stdin_text: str) -> Optional[str]:
    """Combine -p argument and piped stdin cleanly for script/harness invocation."""
    return _split_non_interactive_prompt(prompt_arg, stdin_is_tty, stdin_text)[0]


def _prepare_non_interactive_prompt(
    merged: str,
    human_typed: str,
    piped: Optional[str],
    cwd: Path,
) -> Tuple[str, bool]:
    """Return ``(prompt_to_send, expand_mentions)`` for non-interactive ``-p`` mode.

    Only text the human typed as the ``-p`` argument may trigger ``@file:``/``@git``
    expansion. Piped stdin is untrusted input (a diff, a log, another tool's output), so it
    must never be expanded: ``@file:/etc/passwd`` inside it would otherwise be read and sent
    upstream to the model.
    """
    if not human_typed:
        return merged, False
    if not piped:
        return merged, True
    # Mixed mode: expand only the typed part here, then disable expansion inside
    # stream_plain so the piped block stays verbatim.
    expanded_typed = expand_prompt_mentions(human_typed, cwd).prompt
    return f"{expanded_typed}\n\n---\n[Piped Stdin]\n{piped}", False


def _split_non_interactive_prompt(
    prompt_arg: Optional[str], stdin_is_tty: bool, stdin_text: str
) -> Tuple[Optional[str], str, Optional[str]]:
    """Return ``(merged, human_typed, piped)`` so expansion can apply only to the latter."""
    piped = stdin_text.strip() if not stdin_is_tty else ""
    if prompt_arg is None:
        return (piped if piped else None), "", (piped or None)
    if prompt_arg == "-":
        return piped, "", (piped or None)
    if piped:
        return f"{prompt_arg}\n\n---\n[Piped Stdin]\n{piped}", prompt_arg, piped
    return prompt_arg, prompt_arg, ""


def main() -> int:
    parser = argparse.ArgumentParser(description="Standalone Open-Source TUI CLI for Gemini Web Local Bridge")
    parser.add_argument(
        "-p",
        "--print",
        dest="prompt",
        nargs="?",
        const="-",
        default=None,
        help="Run a single prompt non-interactively (supports piped stdin, e.g. echo hi | cli.py -p)",
    )
    parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="Emit structured JSON output in non-interactive -p mode",
    )
    parser.add_argument(
        "--progress",
        "--live",
        dest="progress_target",
        nargs="?",
        const="",
        default=None,
        help="Inspect real-time Gemini Web conversation progress (optional index/id/URL/title keyword)",
    )
    parser.add_argument(
        "--full",
        dest="full_preview",
        action="store_true",
        help="Include extended thought and answer text when inspecting --progress",
    )
    parser.add_argument(
        "--session",
        dest="session_id",
        default=None,
        help="Bind this CLI/headless call to an isolated concurrent session slot (e.g. --session agent-a; or GWB_SESSION)",
    )
    parser.add_argument(
        "-r",
        "--resume",
        dest="resume_target",
        default=None,
        help="Resume an existing Gemini Web conversation by index, ID, URL, or title keyword (or GWB_RESUME)",
    )
    parser.add_argument(
        "--timeout",
        dest="timeout_s",
        type=float,
        default=None,
        help="Per-call timeout in seconds for headless -p mode (also forwarded via X-Bridge-Timeout; or GWB_TIMEOUT)",
    )
    parser.add_argument(
        "--fresh",
        dest="fresh_workspace",
        action="store_true",
        help="Start interactive CLI with a clean window instead of restoring the previous saved session state",
    )
    args = parser.parse_args()

    timeout_s: Optional[float] = args.timeout_s
    if timeout_s is None:
        env_timeout = (os.environ.get("GWB_TIMEOUT") or "").strip()
        if env_timeout:
            try:
                timeout_s = float(env_timeout)
            except ValueError:
                print(f"Invalid GWB_TIMEOUT value: {env_timeout!r}", file=sys.stderr)
                return 2
    if timeout_s is not None and (not math.isfinite(timeout_s) or timeout_s <= 0):
        print(f"--timeout must be a positive number of seconds (got {timeout_s!r})", file=sys.stderr)
        return 2

    base_url, token = load_connection()
    if not token:
        print(f"Missing bridge_token in {SECRETS_PATH}. Start the bridge first.", file=sys.stderr)
        return 1

    session_key = (args.session_id if args.session_id is not None else os.environ.get("GWB_SESSION") or "").strip()
    resume_target = (args.resume_target if args.resume_target is not None else os.environ.get("GWB_RESUME") or "").strip()
    cli_headers = {"x-goog-api-key": token} if token else {}
    if session_key:
        cli_headers["X-Bridge-Session"] = session_key
    with httpx.Client(trust_env=False, headers=cli_headers) as client:
        if args.progress_target is not None:
            return _emit_progress_plain(
                client,
                base_url,
                args.progress_target,
                full=args.full_preview,
                json_output=args.json_output,
            )

        stdin_is_tty = sys.stdin.isatty()
        stdin_text = "" if stdin_is_tty else sys.stdin.read()
        non_interactive_prompt, human_typed, piped = _split_non_interactive_prompt(
            args.prompt, stdin_is_tty, stdin_text
        )

        if non_interactive_prompt is not None:
            # Only text the human explicitly typed as the -p argument may
            # trigger @file:/@git expansion. Piped stdin is untrusted.
            prompt_to_send, expand_mentions = _prepare_non_interactive_prompt(
                non_interactive_prompt, human_typed, piped, Path.cwd()
            )
            command_text = human_typed if human_typed else (piped or "")
            if _is_removed_goal_command(command_text):
                print(
                    "/goal 已移除。无人值守的多轮自动循环是触发 Google 风控"
                    "（验证码/限流/账号封禁）最主要的原因，所以该模式已被删除。\n"
                    "替代方案: 直接对话或使用 Task 模式逐轮推进；如需批量处理，请自行控制节奏，"
                    "每轮之间留出间隔并留意验证码与限流提示。",
                    file=sys.stderr,
                )
                return 0
            return stream_plain(
                client,
                base_url,
                token,
                prompt_to_send,
                json_output=args.json_output,
                timeout_s=timeout_s,
                expand_mentions=expand_mentions,
                resume_target=resume_target,
                session_key=session_key,
            )
        if resume_target:
            if args.json_output:
                return stream_plain(
                    client,
                    base_url,
                    token,
                    f"/resume {resume_target}",
                    json_output=True,
                    timeout_s=timeout_s,
                    expand_mentions=False,
                    session_key=session_key,
                )
            try:
                client.post(
                    f"{base_url}/v1beta/models/gemini-web:generateContent",
                    json={"contents": [{"role": "user", "parts": [{"text": f"/resume {resume_target}"}]}]},
                    timeout=40.0,
                )
            except Exception:
                pass
        return run_tui(client, base_url, token, session_key=session_key, fresh=args.fresh_workspace)


if __name__ == "__main__":
    raise SystemExit(main())

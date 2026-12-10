"""Unified CLI command router & prompt preprocessor for v1.1 modular features.

Keeps bridge/cli.py thin and clean: cli.py delegates v1.1 slash commands,
prompt mention expansion (@file:/@git), project memory injection (GEMINI.md),
and custom commands (.gemini-bridge/commands/*.md) to FeatureRouter.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from .checkpoint import (
    build_review_prompt,
    create_checkpoint,
    list_checkpoints,
    restore_checkpoint,
)
from .context_inject import expand_prompt_mentions
from .custom_commands import CustomCommand, discover_custom_commands
from .goal_runner import (
    GoalState,
    latest_resumable_goal,
    list_goals,
    load_goal,
    parse_goal_args,
    run_goal_loop,
    save_goal_state,
)
from .memory import (
    find_project_memory,
    init_project_memory,
    load_project_memory,
    wrap_prompt_with_memory,
)
from .plan_mode import PlanState, build_plan_execution_prompt, build_plan_prompt
from .updater import APP_VERSION, check_for_updates, run_safe_update

SendTurnCallback = Callable[[str], Tuple[int, str]]
FetchStateCallback = Callable[[], Optional[Dict[str, Any]]]


class UnexpandedPrompt(str):
    """A prompt derived from untrusted text (git diff / model output).

    The CLI must not run @file:/@git expansion on these prompts a second time.
    """

    skip_mention_expansion = True


class FeatureRouter:
    """Stateful facade bridging v1.1 modular features into the interactive TUI."""

    # Distinct from 0 (done) and 130 (Ctrl+C) so goal loops can pause on detach.
    DETACHED_RC = 3

    def __init__(
        self,
        project_root: Path,
        cwd: Optional[Path] = None,
        reserved_commands: Tuple[str, ...] = (),
    ) -> None:
        self.project_root = project_root.resolve()
        self.cwd = (cwd or Path.cwd()).resolve()
        self.goals_dir = self.project_root / "goals"
        self.reserved_commands = reserved_commands

        self.plan_state = PlanState()
        self.memory_enabled: bool = True
        self._memory_injected_for_session: bool = False
        self.custom_commands: Dict[str, CustomCommand] = {}
        self.reload_custom_commands()

    def reload_custom_commands(self) -> Dict[str, CustomCommand]:
        self.custom_commands = discover_custom_commands(
            self.cwd,
            self.project_root,
            reserved=self.reserved_commands,
        )
        return self.custom_commands

    def extra_slash_entries(self) -> List[Tuple[str, str]]:
        """Return dynamically discovered custom commands for the / autocomplete menu."""
        return [
            (cmd.slash, f"[自定义] {cmd.description}")
            for cmd in self.custom_commands.values()
        ]

    def reset_session_memory_flag(self) -> None:
        self._memory_injected_for_session = False

    def preprocess_prompt(self, user_in: str, console: Console, *, expand_mentions: bool = True) -> str:
        """Expand @file:/@git mentions and inject GEMINI.md on the first session turn.

        ``expand_mentions=False`` is for prompts built from untrusted text such as
        git diffs, model-generated plans, piped stdin or goal feedback.
        """
        low = user_in.strip().lower()
        # Keep built-in server slash commands untouched (e.g. /new, /handoff, /usage, /history)
        if low.startswith("/") and not low.startswith(("/web ", "/raw ", "/mcp ")):
            if low in {"/new", "/handoff"} or low.startswith(("/new ", "/new\t")):
                self.reset_session_memory_flag()
            return user_in

        if expand_mentions:
            res = expand_prompt_mentions(user_in, self.cwd)
            for w in res.warnings:
                console.print(f"[#eab308]{w}[/]")
            if res.injected_files or res.injected_git:
                tags = [f"@file:{f}" for f in res.injected_files]
                if res.injected_git:
                    tags.append("@git")
                console.print(f"[#64748b]已附加本地上下文: {', '.join(tags)}[/]")
            prompt = res.prompt
        else:
            prompt = user_in
        if self.memory_enabled and not self._memory_injected_for_session and not low.startswith("/raw "):
            mem = load_project_memory(self.cwd)
            if mem is not None:
                prompt = wrap_prompt_with_memory(prompt, mem)
                self._memory_injected_for_session = True
                console.print(f"[#64748b]已加载项目记忆: {mem.path.name}[/]")
        return prompt

    def handle_command(
        self,
        user_in: str,
        console: Console,
        client: httpx.Client,
        base_url: str,
        send_turn: SendTurnCallback,
        fetch_state: FetchStateCallback,
    ) -> Tuple[bool, Optional[str]]:
        """Handle v1.1 slash commands.

        Returns `(handled, prompt_to_send)`:
          - `(True, None)`: command completely handled locally (no further turn needed).
          - `(True, prompt)`: command expanded into a prompt that cli.py should send normally.
          - `(False, None)`: not a v1.1 command; cli.py proceeds with its normal flow.
        """
        raw = user_in.strip()
        if not raw.startswith("/"):
            return False, None

        parts = raw.split(" ", 1)
        cmd = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        if cmd == "/init":
            force = "--force" in arg.split()
            ok, path, msg = init_project_memory(self.cwd, force=force)
            style = "#22c55e" if ok else "#eab308"
            console.print(f"[{style}]{msg}[/]")
            if ok:
                self.reset_session_memory_flag()
            return True, None

        if cmd == "/memory":
            sub = arg.lower()
            if sub == "on":
                self.memory_enabled = True
                self.reset_session_memory_flag()
                console.print("[#22c55e]已开启项目记忆自动注入（下次新对话首轮生效）。[/]")
            elif sub == "off":
                self.memory_enabled = False
                console.print("[#94a3b8]已关闭项目记忆自动注入。[/]")
            else:
                mem_path = find_project_memory(self.cwd)
                status = "开启" if self.memory_enabled else "关闭"
                found_str = str(mem_path) if mem_path else "未检测到 GEMINI.md / AGENTS.md（可用 /init 生成）"
                console.print(f"[#60a5fa]项目记忆注入:[/] {status}  ·  当前文件: {found_str}")
            return True, None

        if cmd == "/commands":
            self.reload_custom_commands()
            if not self.custom_commands:
                console.print(
                    "[#94a3b8]暂无自定义命令。可在当前项目创建 `.gemini-bridge/commands/<名称>.md`（支持 `$ARGUMENTS` 占位符），"
                    "输入 `/` 即自动出现在补全菜单中。[/]"
                )
                return True, None
            tbl = Table(title="已加载的自定义斜杠命令", border_style="#334155", header_style="bold #93c5fd")
            tbl.add_column("Command", style="bold #60a5fa", no_wrap=True)
            tbl.add_column("Description", style="#e2e8f0")
            tbl.add_column("Source", style="#64748b")
            for c in self.custom_commands.values():
                tbl.add_row(c.slash, c.description, str(c.source_path))
            console.print(tbl)
            return True, None

        if cmd == "/checkpoint":
            self._handle_checkpoint(arg, console)
            return True, None

        if cmd == "/review":
            ok, prompt_or_err = build_review_prompt(self.cwd, focus=arg)
            if not ok:
                console.print(f"[#eab308]{prompt_or_err}[/]")
                return True, None
            console.print("[#60a5fa]正在将当前 Git 未提交 Diff 送入 Gemini 进行代码审查...[/]")
            return True, UnexpandedPrompt(prompt_or_err)

        if cmd == "/plan":
            return self._handle_plan(arg, console, client, base_url, send_turn, fetch_state)

        if cmd == "/goal":
            self._handle_goal(arg, console, client, base_url, send_turn, fetch_state)
            return True, None

        if cmd == "/reload":
            self._handle_reload_extension(console, client, base_url)
            return True, None

        if cmd == "/update":
            self._handle_update(arg, console, client, base_url, fetch_state)
            return True, None

        # Check user-defined custom slash commands
        self.reload_custom_commands()
        if cmd in self.custom_commands:
            cc = self.custom_commands[cmd]
            rendered = cc.render(arg)
            console.print(f"[#64748b]执行自定义命令 {cc.slash} ({cc.source_path.name})[/]")
            return True, rendered

        return False, None

    def _handle_checkpoint(self, arg: str, console: Console) -> None:
        sub_parts = arg.split(" ", 1) if arg else ["list"]
        sub = sub_parts[0].lower()
        rest = sub_parts[1].strip() if len(sub_parts) > 1 else ""

        if sub == "save":
            ok, msg, _ = create_checkpoint(self.cwd, note=rest)
            console.print(f"[{'#22c55e' if ok else '#ef4444'}]{msg}[/]")
            return
        if sub == "restore":
            if not rest:
                console.print("[#eab308]用法: /checkpoint restore <snapshot_id>（先用 /checkpoint list 查看）[/]")
                return
            ok, msg = restore_checkpoint(self.cwd, rest)
            console.print(f"[{'#22c55e' if ok else '#ef4444'}]{msg}[/]")
            return
        # default: list
        ok, items, err = list_checkpoints(self.cwd)
        if not ok:
            console.print(f"[#eab308]{err}[/]")
            return
        if not items:
            console.print("[#94a3b8]暂无快照。使用 `/checkpoint save [备注]` 创建一个安全快照。[/]")
            return
        tbl = Table(title="Git 安全快照列表 (/checkpoint restore <ID> 回滚)", border_style="#334155", header_style="bold #93c5fd")
        tbl.add_column("ID", style="bold #60a5fa", no_wrap=True)
        tbl.add_column("Commit", style="#c084fc", no_wrap=True)
        tbl.add_column("Created", style="#94a3b8", no_wrap=True)
        tbl.add_column("Note", style="#e2e8f0")
        for cp in items[:15]:
            tbl.add_row(cp.checkpoint_id, cp.commit_hash[:8], cp.created_at, cp.note)
        console.print(tbl)

    def _handle_reload_extension(
        self,
        console: Console,
        client: Optional[httpx.Client],
        base_url: str,
    ) -> bool:
        if client is None or not base_url:
            console.print("[#eab308]桥接客户端未就绪，请稍后重试或手动在 edge://extensions 点击刷新。[/]")
            return False
        console.print("[#60a5fa]正在向浏览器扩展发送热重载指令 (chrome.runtime.reload)...[/]")
        try:
            r = client.post(f"{base_url}/api/extension/reload", timeout=18.0)
            if r.status_code == 503:
                console.print("[#eab308]当前未检测到已连接的浏览器扩展，请先确认专用浏览器已打开并登录 Gemini。[/]")
                return False
            data = r.json() if r.status_code == 200 else {}
            if data.get("ok") and data.get("reconnected"):
                old_v = data.get("old_version") or "?"
                new_v = data.get("new_version") or "?"
                console.print(f"[bold #22c55e]✓ 浏览器扩展已热重载并重连 ({old_v} -> {new_v})[/]")
                return True
            if data.get("ok"):
                console.print(f"[#eab308]{data.get('error') or '已发送重载指令，等待扩展重新连接。'}[/]")
                return True
            console.print(f"[#eab308]{data.get('error') or f'扩展热重载失败 (HTTP {r.status_code})'}[/]")
            return False
        except Exception as exc:
            console.print(f"[#eab308]扩展热重载失败: {exc}（可手动在 edge://extensions 点击刷新）[/]")
            return False

    def _handle_update(
        self,
        arg: str,
        console: Console,
        client: Optional[httpx.Client],
        base_url: str,
        fetch_state: FetchStateCallback,
    ) -> None:
        tokens = set(arg.lower().split()) if arg else set()
        st = fetch_state() or {}
        cfg = st.get("config") if isinstance(st.get("config"), dict) else None

        if "--check" in tokens or "check" in tokens:
            console.print(f"[#60a5fa]正在检查 GitHub 最新版本（当前 v{APP_VERSION}）...[/]")
            res = check_for_updates(self.project_root, current_version=APP_VERSION, config=cfg, force=True)
            if res.disabled:
                console.print(
                    "[#94a3b8]版本检查已关闭（config.json 中 check_updates=false 或设置了 GWB_NO_UPDATE_CHECK=1）。[/]"
                )
                return
            if res.error:
                console.print(f"[#eab308]无法连接 GitHub Releases 检查更新: {res.error}[/]")
                return
            if res.has_update and res.latest_version:
                console.print(
                    f"[bold #22c55e]✦ 发现新版本 v{res.latest_version}[/] [#94a3b8]（当前 v{APP_VERSION}）[/]\n"
                    f"[#94a3b8]更新日志: {res.release_url}[/]\n"
                    "[#60a5fa]输入 /update 即可安全拉取更新（100% 保留 profiles/、config.json 与 secrets.json）。[/]"
                )
            else:
                ver_label = f"v{res.latest_version}" if res.latest_version else f"v{APP_VERSION}"
                console.print(f"[#22c55e]当前已是最新版本 (v{APP_VERSION} / 远端 {ver_label})。[/]")
            return

        console.print("[#60a5fa]正在安全拉取最新版本 (git pull --ff-only origin main)...[/]")
        out = run_safe_update(self.project_root)
        if not out.ok:
            console.print(f"[#eab308]{out.message}[/]")
            return
        style = "#22c55e" if out.updated else "#94a3b8"
        console.print(f"[{style}]{out.message}[/]")
        if out.updated and out.extension_changed and client is not None and base_url:
            self._handle_reload_extension(console, client, base_url)

    def _handle_plan(
        self,
        arg: str,
        console: Console,
        client: httpx.Client,
        base_url: str,
        send_turn: SendTurnCallback,
        fetch_state: FetchStateCallback,
    ) -> Tuple[bool, Optional[str]]:
        low = arg.lower()
        if not arg or low == "status":
            if not self.plan_state.active:
                console.print("[#94a3b8]当前未处于规划模式。用法: `/plan <任务描述>`（只读出方案，不改文件）[/]")
            else:
                console.print(
                    Panel(
                        f"目标: {self.plan_state.objective}\n"
                        f"方案已生成: {'是' if self.plan_state.last_plan else '否'}\n"
                        f"可用操作: `/plan run`（按方案执行） · `/plan goal [--verify \"命令\"]`（转长任务闭环） · `/plan off`（退出）",
                        title="[bold #60a5fa]/plan 规划模式[/]",
                        border_style="#334155",
                    )
                )
            return True, None

        if low == "off":
            self.plan_state.clear()
            console.print("[#94a3b8]已退出 /plan 规划模式。[/]")
            return True, None

        if low == "run":
            if not self.plan_state.last_plan:
                console.print("[#eab308]还没有已生成的方案，请先运行 `/plan <任务描述>`。[/]")
                return True, None
            exec_prompt = build_plan_execution_prompt(self.plan_state)
            self.plan_state.clear()
            console.print("[#22c55e]已确认方案，正在按计划执行...[/]")
            return True, UnexpandedPrompt(exec_prompt)

        if low == "goal" or low.startswith("goal "):
            if not self.plan_state.last_plan:
                console.print("[#eab308]还没有已生成的方案，请先运行 `/plan <任务描述>`。[/]")
                return True, None
            extra_flags = arg[4:].strip()
            combined_obj = f"{self.plan_state.objective}\n\nApproved Plan:\n{self.plan_state.last_plan}"
            _, cfg = parse_goal_args(extra_flags)
            self.plan_state.clear()
            state = GoalState(
                goal_id=f"goal_{time.strftime('%Y%m%d_%H%M%S')}",
                objective=combined_obj,
                cwd=str(self.cwd),
                config=cfg,
            )
            self._run_goal_loop(state, console, send_turn, fetch_state)
            return True, None

        # Start new read-only planning turn
        self.plan_state.start(arg)
        plan_prompt = build_plan_prompt(arg)
        console.print("[#60a5fa]进入只读 /plan 模式，正在生成实现方案（不会修改文件）...[/]")
        rc, answer = send_turn(plan_prompt)
        if rc == 0 and answer.strip():
            self.plan_state.record_plan(answer)
            console.print(
                "[#22c55e]方案已记录。[/] 输入 `/plan run` 立即执行，或 `/plan goal --verify \"pytest\"` 转入自主长任务闭环，或 `/plan off` 取消。"
            )
        return True, None

    def _handle_goal(
        self,
        arg: str,
        console: Console,
        client: httpx.Client,
        base_url: str,
        send_turn: SendTurnCallback,
        fetch_state: FetchStateCallback,
    ) -> None:
        if not arg or arg.lower() == "help":
            console.print(
                Panel(
                    "用法:\n"
                    "  [bold #60a5fa]/goal <目标描述>[/] [--verify \"pytest\"] [--max 12] [--cooldown 3] [--min-quota 10] [--no-checkpoint]\n"
                    "  [bold #60a5fa]/goal list[/]             查看历史长任务记录\n"
                    "  [bold #60a5fa]/goal status [id][/]      查看最近或指定长任务状态\n"
                    "  [bold #60a5fa]/goal resume [id][/]      从断点续跑已暂停/中断的长任务\n"
                    "\n中途纠偏: 在当前项目新建/修改 `STEERING.md`，下一轮自动注入。\n"
                    "安全提示: 默认内置 3 秒轮间冷却、12 轮上限、官方配额 ≤10% 自动暂停，避免高频触发网页风控。",
                    title="[bold #c084fc]/goal 自主长任务闭环[/]",
                    border_style="#334155",
                )
            )
            return

        parts = arg.split(" ", 1)
        sub = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""

        if sub == "list":
            goals = list_goals(self.goals_dir)
            if not goals:
                console.print("[#94a3b8]暂无长任务记录。[/]")
                return
            tbl = Table(title="长任务记录 (goals/)", border_style="#334155", header_style="bold #93c5fd")
            tbl.add_column("ID", style="bold #60a5fa", no_wrap=True)
            tbl.add_column("Status", style="#c084fc", no_wrap=True)
            tbl.add_column("Turns", style="#94a3b8", no_wrap=True)
            tbl.add_column("Objective", style="#e2e8f0")
            for g in goals[:15]:
                obj_lines = (g.objective or "").splitlines()
                obj_short = (obj_lines[0] if obj_lines else "")[:55]
                tbl.add_row(g.goal_id, g.status, f"{g.current_turn}/{g.config.max_turns}", obj_short)
            console.print(tbl)
            return

        if sub == "status":
            g = load_goal(self.goals_dir, rest) if rest else (list_goals(self.goals_dir)[0] if list_goals(self.goals_dir) else None)
            if g is None:
                console.print("[#94a3b8]未找到对应的长任务记录。[/]")
                return
            console.print(
                Panel(
                    f"ID: {g.goal_id}\n"
                    f"状态: {g.status}  ·  轮数: {g.current_turn}/{g.config.max_turns}\n"
                    f"验收命令: {g.config.verify_cmd or '(无)'}  ·  快照: {g.checkpoint_id or '(无)'}\n"
                    f"目标: {g.objective[:200]}\n"
                    f"停止原因: {g.stop_reason or '(无)'}",
                    title=f"[bold #c084fc]Goal 状态: {g.goal_id}[/]",
                    border_style="#334155",
                )
            )
            return

        if sub == "resume":
            g = load_goal(self.goals_dir, rest) if rest else latest_resumable_goal(self.goals_dir)
            if g is None:
                console.print("[#eab308]没有可续跑的长任务（可用 `/goal list` 查看）。[/]")
                return
            if g.current_turn >= g.config.max_turns:
                g.config.max_turns += 6
                console.print(f"[#60a5fa]原轮数上限已满，本次续跑自动扩展上限至 {g.config.max_turns} 轮。[/]")
            console.print(f"[#22c55e]正在续跑长任务 {g.goal_id}（当前第 {g.current_turn} 轮）...[/]")
            self._run_goal_loop(g, console, send_turn, fetch_state)
            return

        # Launch a brand-new goal
        objective, cfg = parse_goal_args(arg)
        if not objective:
            console.print("[#eab308]请提供明确的目标描述，例如: `/goal 修复登录单测 --verify \"pytest\"`[/]")
            return
        for warning in getattr(cfg, "warnings", None) or []:
            console.print(f"[bold #eab308]⚠ 风控提示:[/] [#eab308]{warning}[/]")
        state = GoalState(
            goal_id=f"goal_{time.strftime('%Y%m%d_%H%M%S')}",
            objective=objective,
            cwd=str(self.cwd),
            config=cfg,
        )
        self._run_goal_loop(state, console, send_turn, fetch_state)

    def _run_goal_loop(
        self,
        state: GoalState,
        console: Console,
        send_turn: SendTurnCallback,
        fetch_state: FetchStateCallback,
    ) -> GoalState:
        """Run a goal loop, pausing (not advancing) if the user detaches a turn."""
        detached = {"value": False}

        def _send_without_expansion(prompt: str) -> Tuple[int, str]:
            rc, answer = send_turn(UnexpandedPrompt(prompt))
            if rc == self.DETACHED_RC:
                detached["value"] = True
                # 130 is the goal runner's existing "user paused" code.
                return 130, answer
            return rc, answer

        result = run_goal_loop(
            state=state,
            goals_dir=self.goals_dir,
            send_turn=_send_without_expansion,
            fetch_state=fetch_state,
            log=lambda m: console.print(m),
        )
        if detached["value"]:
            result.status = "paused"
            result.stop_reason = "用户通过 Ctrl+B 将任务切至后台，长任务已暂停，可稍后续跑。"
            save_goal_state(self.goals_dir, result)
        return result

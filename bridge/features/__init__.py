"""Modular v1.1 feature package for Gemini Web Bridge CLI.

Each capability lives in its own focused module so individual features can be
upgraded, tested, or replaced independently without bloating bridge/cli.py.
"""

from .checkpoint import (
    CheckpointInfo,
    build_review_prompt,
    create_checkpoint,
    list_checkpoints,
    restore_checkpoint,
)
from .context_inject import MentionResult, collect_git_context, expand_prompt_mentions
from .custom_commands import CustomCommand, discover_custom_commands
from .goal_runner import (
    DONE_MARKER,
    GoalConfig,
    GoalState,
    GoalTurnRecord,
    latest_resumable_goal,
    list_goals,
    load_goal,
    parse_goal_args,
    run_goal_loop,
    run_verify_command,
    save_goal_state,
)
from .memory import (
    ProjectMemory,
    find_project_memory,
    init_project_memory,
    load_project_memory,
    wrap_prompt_with_memory,
)
from .plan_mode import PlanState, build_plan_execution_prompt, build_plan_prompt
from .router import FeatureRouter
from .updater import (
    APP_VERSION,
    MIN_EXTENSION_VERSION,
    UpdateActionResult,
    UpdateCheckResult,
    check_for_updates,
    is_extension_outdated,
    is_newer_version,
    parse_semver,
    read_cached_update_status,
    run_safe_update,
    start_background_update_check,
)

V11_SLASH_COMMANDS = [
    ("/goal", "启动自主长任务闭环 (/goal <目标> [--verify \"命令\"] [--max 12] | status | list | resume)"),
    ("/plan", "只读规划模式 (/plan <任务> 产出方案 -> /plan run 执行 或 /plan goal 转长任务)"),
    ("/review", "一键审查当前 Git 未提交改动 (/review [关注重点])"),
    ("/checkpoint", "Git 安全快照管理 (/checkpoint save [备注] | list | restore <id>)"),
    ("/init", "扫描当前项目生成 GEMINI.md 持久记忆文件 (/init [--force])"),
    ("/memory", "查看或开关当前目录 GEMINI.md/AGENTS.md 自动注入 (/memory [on|off])"),
    ("/commands", "列出当前加载的自定义斜杠命令 (.gemini-bridge/commands/*.md)"),
    ("/reload", "一键热重载浏览器扩展 (无需打开 edge://extensions)"),
    ("/update", "检查并安全升级至最新版，保留登录态与配置 (/update [--check])"),
]

__all__ = [
    "APP_VERSION",
    "CheckpointInfo",
    "CustomCommand",
    "DONE_MARKER",
    "FeatureRouter",
    "GoalConfig",
    "GoalState",
    "GoalTurnRecord",
    "MIN_EXTENSION_VERSION",
    "MentionResult",
    "PlanState",
    "ProjectMemory",
    "UpdateActionResult",
    "UpdateCheckResult",
    "V11_SLASH_COMMANDS",
    "build_plan_execution_prompt",
    "build_plan_prompt",
    "build_review_prompt",
    "check_for_updates",
    "collect_git_context",
    "create_checkpoint",
    "discover_custom_commands",
    "expand_prompt_mentions",
    "find_project_memory",
    "init_project_memory",
    "is_extension_outdated",
    "is_newer_version",
    "latest_resumable_goal",
    "list_checkpoints",
    "list_goals",
    "load_goal",
    "load_project_memory",
    "parse_goal_args",
    "parse_semver",
    "read_cached_update_status",
    "restore_checkpoint",
    "run_goal_loop",
    "run_safe_update",
    "run_verify_command",
    "save_goal_state",
    "start_background_update_check",
    "wrap_prompt_with_memory",
]

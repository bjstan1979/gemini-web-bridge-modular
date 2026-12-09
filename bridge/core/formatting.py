"""Formatting and argument-parsing helpers for slash commands and progress reports."""

from __future__ import annotations

import shlex
from typing import Any, Dict, List, Tuple


def _format_bytes(num_bytes: int) -> str:
    n = max(0, int(num_bytes))
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.1f} MB"


def _parse_download_selector(raw_arg: str) -> Tuple[str, Dict[str, Any]]:
    """Parse `/download` argument into ('list', {}) or ('download', selector)."""
    arg = (raw_arg or "").strip()
    low = arg.lower()
    if low in {"list", "ls"}:
        return "list", {}
    if not arg or low == "latest":
        return "download", {"mode": "latest"}
    if low == "all":
        return "download", {"mode": "all"}
    if arg.isdigit():
        return "download", {"mode": "index", "index": int(arg)}
    return "download", {"mode": "name", "query": arg}


def _parse_progress_args(raw_arg: str) -> Tuple[str, bool]:
    """Parse `/progress [target] [--full]` into `(target, full)`."""
    arg = (raw_arg or "").strip()
    if not arg:
        return "", False
    try:
        tokens = shlex.split(arg)
    except ValueError:
        tokens = arg.split()
    full = False
    target_parts: List[str] = []
    for tok in tokens:
        if tok in {"--full", "-f"}:
            full = True
        else:
            target_parts.append(tok)
    return " ".join(target_parts).strip(), full


def format_progress_markdown(report: Dict[str, Any]) -> str:
    """Format a live conversation progress report for CLI / local agent consumption."""
    phase = str(report.get("phase") or "unknown")
    conv = report.get("conversation") or {}
    dom = report.get("dom") or {}
    content = report.get("content") or {}
    bridge_turn = report.get("bridge_turn")
    last_turn = report.get("last_turn_summary")
    matched = report.get("matched_conversation") or {}

    title = str(conv.get("title") or matched.get("title") or "Gemini Web")
    conv_id = str(conv.get("id") or matched.get("id") or "")
    url = str(conv.get("url") or matched.get("url") or "")
    source = str(report.get("source") or "none")

    lines = [f"### Gemini Web Live Progress (`phase={phase}`)"]
    lines.append(f"- **Conversation**: `{title}`" + (f" (`{conv_id}`)" if conv_id else ""))
    if url:
        lines.append(f"- **URL**: `{url}` (source=`{source}`)")
    lines.append(
        f"- **Model / Mode**: `{conv.get('active_model') or 'Unknown'}` | "
        f"**Thinking**: `{conv.get('thinking_level') or 'Default'}` | "
        f"**Mode**: `{conv.get('chat_mode') or 'Chat'}`"
    )
    lines.append(
        f"- **Generating**: `{bool(report.get('is_generating'))}` | "
        f"**Bridge Lock**: `{bool(report.get('bridge_busy'))}` | "
        f"**Turns**: {int(dom.get('user_turn_count') or 0)} user / {int(dom.get('response_count') or 0)} model"
    )
    if dom.get("stop_visible") or dom.get("spinning") or dom.get("active_confirmation_cards"):
        lines.append(
            f"- **Live Signals**: stop_button=`{bool(dom.get('stop_visible'))}`, "
            f"spinner=`{bool(dom.get('spinning'))}`, "
            f"pending_approvals=`{int(dom.get('active_confirmation_cards') or 0)}`"
        )

    if bridge_turn:
        lines.append(
            f"- **Active Bridge Turn**: `{bridge_turn.get('turn_id')}` | stage=`{bridge_turn.get('stage')}` | "
            f"elapsed=`{bridge_turn.get('elapsed_s')}s` | "
            f"streamed={bridge_turn.get('text_chars', 0)} chars, thought={bridge_turn.get('thought_chars', 0)} chars"
        )
        if bridge_turn.get("prompt_preview"):
            lines.append(f"- **Bridge Prompt**: {bridge_turn['prompt_preview']}")
    elif last_turn:
        lines.append(
            f"- **Last Bridge Turn**: `{last_turn.get('turn_id')}` status=`{last_turn.get('status')}` "
            f"({last_turn.get('elapsed_s')}s, {last_turn.get('text_chars', 0)} chars)"
        )

    if report.get("error"):
        lines.append(f"- **Error**: `{report['error']}`")
    page_err = dom.get("page_error")
    if isinstance(page_err, dict) and page_err.get("error"):
        lines.append(f"- **Page Error (`{page_err.get('code') or 'error'}`)**: {page_err['error']}")

    conf_cards = dom.get("confirmation_cards") or []
    if conf_cards:
        lines.append("\n**Pending Confirmation Cards:**")
        for c in conf_cards:
            lines.append(f"- {c}")

    tool_cards = dom.get("tool_cards") or []
    if tool_cards:
        lines.append(f"\n**Tool / Execution Cards in Latest Turn ({int(dom.get('tool_cards_in_last_turn') or len(tool_cards))}):**")
        for tc in tool_cards:
            lines.append(f"- {tc}")

    if content.get("last_user_prompt"):
        lines.append(f"\n**Latest User Prompt:**\n> {content['last_user_prompt']}")

    if content.get("thought_header") or content.get("thought_preview"):
        hdr = f" ({content['thought_header']})" if content.get("thought_header") else ""
        t_chars = int(content.get("thought_chars") or 0)
        lines.append(f"\n**Latest Thinking / Trajectory{hdr}** *({t_chars} chars)*:")
        if content.get("thought_preview"):
            tp = str(content["thought_preview"])
            if tp.count("```") % 2 == 1:
                tp += "\n```"
            lines.append(tp)

    if content.get("answer_preview"):
        a_chars = int(content.get("answer_chars") or 0)
        ap = str(content["answer_preview"])
        if ap.count("```") % 2 == 1:
            ap += "\n```"
        lines.append(f"\n**Latest Answer Preview** *({a_chars} chars)*:\n{ap}")

    gen_files = dom.get("generated_files") or []
    if gen_files:
        lines.append(f"\n**Generated Files in Chat ({len(gen_files)}):**")
        for gf in gen_files:
            meta = f" ({gf['fileType']})" if gf.get("fileType") else ""
            lines.append(f"- {gf.get('index')}. `{gf.get('filename')}`{meta}")

    return "\n".join(lines)


def _close_unbalanced_fences(text: str) -> str:
    """Append a closing Markdown code fence if truncated mid-block."""
    s = str(text or "")
    if s.count("```") % 2 == 1:
        s += "\n```"
    return s


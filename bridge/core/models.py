"""Core state models and conversation metadata helpers."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from fastapi import WebSocket

_CONV_ID_RE = re.compile(r"/app/([a-zA-Z0-9_-]{6,})")
_GENERIC_CONV_TITLE_RE = re.compile(
    r"^(?:New Chat|Untitled(?: Chat)?|新对话|发起新对话|Chat [a-zA-Z0-9_-]{6,8})$",
    re.I,
)


@dataclass
class ExtensionConnection:
    client_id: str
    ws: WebSocket
    profile_id: str = "default"
    version: str = ""
    connected_at: float = field(default_factory=time.time)
    last_seen: float = field(default_factory=time.time)
    tab_id: Optional[int] = None
    url: str = ""
    active_model: str = ""
    thinking_level: str = ""
    available_models: List[str] = field(default_factory=list)
    available_thinking_levels: List[str] = field(default_factory=list)
    chat_mode: str = ""
    conversation_id: str = ""
    conversation_title: str = ""
    is_new_chat: bool = True
    aa_stats: Dict[str, Any] = field(default_factory=lambda: {"totalClicks": 0, "todayClicks": 0})
    editor_ready: bool = False


@dataclass
class SessionMetrics:
    turn_count: int = 0
    tool_card_count: int = 0
    est_input_tokens: int = 0
    est_output_tokens: int = 0
    pending_handoff_brief: str = ""
    last_handoff_path: str = ""
    last_failed_prompt: str = ""
    last_error: str = ""

    def total_est_tokens(self, tokens_per_tool: int = 2000) -> int:
        return self.est_input_tokens + self.est_output_tokens + self.tool_card_count * tokens_per_tool

    def reset(self) -> None:
        self.turn_count = 0
        self.tool_card_count = 0
        self.est_input_tokens = 0
        self.est_output_tokens = 0
        self.last_error = ""


def _extract_conv_id(url: str) -> str:
    m = _CONV_ID_RE.search(url or "")
    return m.group(1) if m else ""


def _update_extension_conversation_meta(
    conn: ExtensionConnection,
    *,
    url: Optional[str] = None,
    conversation_id: Optional[str] = None,
    conversation_title: Optional[str] = None,
    is_new_chat: Optional[bool] = None,
    prefer_provided_title: bool = False,
) -> None:
    """Keep ExtensionConnection conversation URL, ID, title, and new-chat flag consistent."""
    prev_conv_id = conn.conversation_id or _extract_conv_id(conn.url)
    if url is not None:
        conn.url = str(url or "")
    new_conv_id = str(conversation_id if conversation_id is not None else _extract_conv_id(conn.url)).strip()
    if not new_conv_id and conn.url:
        new_conv_id = _extract_conv_id(conn.url)

    if new_conv_id != prev_conv_id:
        conn.conversation_title = ""
    conn.conversation_id = new_conv_id

    if is_new_chat is not None:
        conn.is_new_chat = bool(is_new_chat)
    elif conn.url and not new_conv_id and conn.url.rstrip("/").endswith("/app"):
        conn.is_new_chat = True
    elif new_conv_id:
        conn.is_new_chat = False

    if conn.is_new_chat:
        conn.conversation_id = ""
        conn.conversation_title = "New Chat"
        return

    incoming_title = " ".join(str(conversation_title or "").split())
    if incoming_title:
        cur_title = conn.conversation_title
        if (
            prefer_provided_title
            or not cur_title
            or _GENERIC_CONV_TITLE_RE.match(cur_title)
            or not _GENERIC_CONV_TITLE_RE.match(incoming_title)
        ):
            conn.conversation_title = incoming_title


def _reset_extension_to_new_chat(ext: ExtensionConnection, url: str = "") -> None:
    _update_extension_conversation_meta(
        ext,
        url=url or "https://gemini.google.com/app",
        conversation_id="",
        conversation_title="New Chat",
        is_new_chat=True,
        prefer_provided_title=True,
    )

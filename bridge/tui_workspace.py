"""Persistent workspace state for the interactive TUI CLI.

Automatically saves and restores the interactive CLI window state across exits:
  - Active session index & all concurrent multi-task sessions (#1, #2, ...)
  - Per-session Gemini Web conversation metadata (conversation_id, url, title)
  - Per-session recent transcript (user prompts, thought summaries, Markdown answers)
  - UI preferences (trace_mode), Ctrl+T trace history, and existing queued attachments
"""

from __future__ import annotations

import json
import os
import threading
import uuid
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

WORKSPACE_STATE_VERSION = 1
MAX_TRANSCRIPT_PER_SESSION = 20
MAX_ANSWER_CHARS = 65_536
MAX_PROMPT_CHARS = 16_384
MAX_TRACE_HISTORY = 30


def workspace_state_path(project_root: Path, session_key: str = "") -> Path:
    """Return the JSON path used to persist interactive TUI window state.

    Primary CLI uses `logs/tui_workspace_state.json`.
    Standalone `--session <id>` CLIs get isolated state files so independent
    terminal windows never overwrite each other.
    """
    logs_dir = Path(project_root) / "logs"
    clean = re.sub(r"[^a-zA-Z0-9._-]+", "_", (session_key or "").strip()).strip("._-")
    if not clean:
        return logs_dir / "tui_workspace_state.json"
    return logs_dir / f"tui_workspace_state.{clean[:48]}.json"


def normalize_transcript_entry(raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    prompt = str(raw.get("prompt") or "")[:MAX_PROMPT_CHARS]
    answer = str(raw.get("answer") or "")[:MAX_ANSWER_CHARS]
    status = str(raw.get("status") or "done")
    if status not in {"done", "error", "cancelled"}:
        status = "done"
    error = str(raw.get("error") or "")[:2048]
    if not prompt and not answer and not error:
        return None
    steps_raw = raw.get("thought_steps")
    thought_steps: List[str] = []
    if isinstance(steps_raw, list):
        for s in steps_raw[:60]:
            txt = str(s or "").strip()
            if txt:
                thought_steps.append(txt[:500])
    try:
        elapsed_s = max(0, int(raw.get("elapsed_s") or 0))
    except Exception:
        elapsed_s = 0
    try:
        ts = float(raw.get("ts") or time.time())
    except Exception:
        ts = time.time()
    return {
        "prompt": prompt,
        "answer": answer,
        "thought_steps": thought_steps,
        "elapsed_s": elapsed_s,
        "status": status,
        "error": error,
        "ts": ts,
    }


def save_workspace_state(
    path: Path,
    *,
    task_snapshot: Dict[str, Any],
    trace_mode: str = "collapsed",
    queued_attachments: Optional[List[str]] = None,
    turn_history: Optional[List[Dict[str, Any]]] = None,
) -> bool:
    """Atomically write the TUI workspace snapshot to disk."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        clean_trace_mode = trace_mode if trace_mode in {"collapsed", "expanded", "hidden"} else "collapsed"
        clean_attachments = [str(p) for p in (queued_attachments or []) if str(p).strip()][:20]
        clean_history: List[Dict[str, Any]] = []
        for item in (turn_history or [])[-MAX_TRACE_HISTORY:]:
            if not isinstance(item, dict):
                continue
            steps = [str(s)[:500] for s in (item.get("steps") or [])[:60] if str(s).strip()]
            if not steps:
                continue
            clean_history.append(
                {
                    "turn_no": int(item.get("turn_no") or (len(clean_history) + 1)),
                    "prompt": str(item.get("prompt") or "")[:MAX_PROMPT_CHARS],
                    "steps": steps,
                    "elapsed_s": max(1, int(item.get("elapsed_s") or 1)),
                }
            )

        payload: Dict[str, Any] = {
            "version": WORKSPACE_STATE_VERSION,
            "saved_at": datetime.now(timezone.utc).isoformat(),
            "trace_mode": clean_trace_mode,
            "queued_attachments": clean_attachments,
            "turn_history": clean_history,
            "tasks": task_snapshot,
        }
        tmp_path = path.with_suffix(path.suffix + f".{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.tmp")
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_path, path)
        return True
    except Exception:
        return False


def load_workspace_state(path: Path) -> Optional[Dict[str, Any]]:
    """Load and validate a previously saved TUI workspace snapshot."""
    try:
        if not path.exists() or not path.is_file():
            return None
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        tasks = raw.get("tasks")
        if not isinstance(tasks, dict) or not isinstance(tasks.get("sessions"), list):
            return None

        trace_mode = str(raw.get("trace_mode") or "collapsed")
        if trace_mode not in {"collapsed", "expanded", "hidden"}:
            trace_mode = "collapsed"

        existing_attachments: List[str] = []
        for p in raw.get("queued_attachments") or []:
            ps = str(p or "").strip()
            if ps and Path(ps).exists() and ps not in existing_attachments:
                existing_attachments.append(ps)

        history: List[Dict[str, Any]] = []
        for item in (raw.get("turn_history") or [])[-MAX_TRACE_HISTORY:]:
            if not isinstance(item, dict):
                continue
            steps = [str(s) for s in (item.get("steps") or []) if str(s).strip()]
            if not steps:
                continue
            try:
                elapsed_val = max(1, int(item.get("elapsed_s") or 1))
            except (TypeError, ValueError):
                elapsed_val = 1
            history.append(
                {
                    "turn_no": len(history) + 1,
                    "prompt": str(item.get("prompt") or ""),
                    "steps": steps,
                    "elapsed_s": elapsed_val,
                }
            )

        return {
            "version": int(raw.get("version") or WORKSPACE_STATE_VERSION),
            "saved_at": str(raw.get("saved_at") or ""),
            "trace_mode": trace_mode,
            "queued_attachments": existing_attachments,
            "turn_history": history,
            "tasks": tasks,
        }
    except Exception:
        return None

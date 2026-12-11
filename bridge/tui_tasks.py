"""Interactive TUI multi-task session manager with live detach/re-attach support.

Allows a single interactive CLI window to:
  1. Start a long-running Gemini Task in a background SSE reader thread.
  2. Detach from the live stream (`Ctrl+B`) without cancelling the running task.
  3. Open a brand-new concurrent session (`/new` or `/bg`) backed by the
     bridge server's independent Chrome window SlotPool (`X-Bridge-Session`).
  4. Switch between sessions (`/task <N>` / `/switch <N>`), either re-attaching
     to an in-flight stream or displaying a background-completed response.
"""

from __future__ import annotations

import codecs
import json
import threading
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx

from bridge.turn_errors import detect_turn_error_code
from bridge.tui_workspace import MAX_TRANSCRIPT_PER_SESSION, normalize_transcript_entry


_TRANSIENT_ERRORS = (
    httpx.ConnectError,
    httpx.RemoteProtocolError,
    httpx.ReadError,
    httpx.WriteError,
    httpx.ConnectTimeout,
)


@dataclass
class TurnJob:
    job_id: int
    session_index: int
    session_key: str
    prompt: str
    started_at: float = field(default_factory=time.monotonic)
    finished_at: float = 0.0
    status: str = "running"  # running | done | error | cancelled
    error: str = ""
    events: List[Tuple[str, str]] = field(default_factory=list)  # ("thought" | "answer", text)
    answer_chunks: List[str] = field(default_factory=list)
    thought_chunks: List[str] = field(default_factory=list)
    unseen_done: bool = False
    attached: bool = False
    transcript_recorded: bool = False
    cond: threading.Condition = field(default_factory=threading.Condition)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    thread: Optional[threading.Thread] = None

    @property
    def elapsed_s(self) -> int:
        end = self.finished_at if self.finished_at > 0 else time.monotonic()
        return max(0, int(end - self.started_at))

    @property
    def answer_text(self) -> str:
        with self.cond:
            return "".join(self.answer_chunks)

    @property
    def thought_text(self) -> str:
        with self.cond:
            return "".join(self.thought_chunks)

    def push_event(self, kind: str, text: str) -> None:
        if not text:
            return
        with self.cond:
            self.events.append((kind, text))
            if kind == "thought":
                self.thought_chunks.append(text)
            else:
                self.answer_chunks.append(text)
            self.cond.notify_all()

    def finish(self, status: str, *, error: str = "") -> None:
        with self.cond:
            if self.status != "running":
                return
            self.status = status
            self.error = error
            self.finished_at = time.monotonic()
            if not self.attached and status in {"done", "error"}:
                self.unseen_done = True
            self.cond.notify_all()

    def detach(self) -> None:
        """Atomically mark detached; preserves an unread flag set by a concurrent finish()."""
        with self.cond:
            self.attached = False
            if self.status in {"done", "error"}:
                self.unseen_done = True
            self.cond.notify_all()

    def read_events_since(self, cursor: int, *, wait_s: float = 0.05) -> Tuple[List[Tuple[str, str]], int, str, str]:
        """Return `(new_events, next_cursor, status, error)`, waiting briefly if still running."""
        with self.cond:
            if cursor >= len(self.events) and self.status == "running" and wait_s > 0:
                self.cond.wait(timeout=wait_s)
            batch = list(self.events[cursor:])
            return batch, cursor + len(batch), self.status, self.error


@dataclass
class TuiTaskSession:
    index: int
    session_key: str  # "" for primary slot_0; "tui-2" etc. for secondary slots
    title: str = "主会话"
    current_job: Optional[TurnJob] = None
    history: List[TurnJob] = field(default_factory=list)
    turn_count: int = 0
    conversation_id: str = ""
    conversation_url: str = ""
    transcript: List[Dict[str, Any]] = field(default_factory=list)
    web_phase: str = ""
    web_synced: bool = False

    @property
    def is_running(self) -> bool:
        return bool(self.current_job and self.current_job.status == "running")

    @property
    def has_unseen_result(self) -> bool:
        return bool(
            self.current_job
            and self.current_job.status in {"done", "error"}
            and self.current_job.unseen_done
        )

    @property
    def status_label(self) -> str:
        job = self.current_job
        if not job:
            return "idle"
        if job.status == "running":
            return f"running ({job.elapsed_s}s)"
        if job.status == "done":
            return "unread" if job.unseen_done else "done"
        if job.status == "error":
            return "error_unread" if job.unseen_done else "error"
        return job.status


def _default_client_factory(headers: Dict[str, str]) -> httpx.Client:
    return httpx.Client(trust_env=False, headers=headers)



def _norm_dedupe_text(text: str) -> str:
    """Canonicalize text for duplicate-turn detection (whitespace + @mention prefix tolerant)."""
    s = str(text or "").strip()
    if not s:
        return ""
    s = re.sub(r"(^|[\s(>❯「『（【])@([A-Za-z0-9_.-]{2,})", r"\1\2", s)
    return re.sub(r"\s+", "", s)


def _is_same_transcript_turn(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    pa = _norm_dedupe_text(str(a.get("prompt") or ""))
    pb = _norm_dedupe_text(str(b.get("prompt") or ""))
    aa = _norm_dedupe_text(str(a.get("answer") or ""))
    ab = _norm_dedupe_text(str(b.get("answer") or ""))
    if not pa and not aa:
        return False
    if pa == pb and aa == ab:
        return True
    # Also treat as same turn if prompt matches and the earlier entry was an unfinished/empty placeholder
    if pa and pa == pb and (not aa) and ab:
        return True
    return False


class TuiTaskManager:
    """Tracks multiple interactive TUI sessions and their background SSE turn jobs."""

    def __init__(
        self,
        *,
        base_url: str,
        token: str,
        primary_session_key: str = "",
        max_sessions: int = 3,
        client_factory: Optional[Callable[[Dict[str, str]], Any]] = None,
        on_job_finished: Optional[Callable[[TuiTaskSession, TurnJob], None]] = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.primary_session_key = primary_session_key
        self.max_sessions = max(1, min(6, int(max_sessions)))
        self._client_factory = client_factory or _default_client_factory
        self._on_job_finished = on_job_finished
        self._next_job_id = 1
        self._next_session_index = 2
        self._lock = threading.RLock()
        first_title = primary_session_key or "主会话"
        self.sessions: Dict[int, TuiTaskSession] = {
            1: TuiTaskSession(index=1, session_key=primary_session_key, title=first_title)
        }
        self.active_index: int = 1

    @property
    def active_session(self) -> TuiTaskSession:
        with self._lock:
            if self.active_index not in self.sessions:
                if not self.sessions:
                    first_title = self.primary_session_key or "主会话"
                    self.sessions[1] = TuiTaskSession(
                        index=1,
                        session_key=self.primary_session_key,
                        title=first_title,
                    )
                self.active_index = min(self.sessions.keys())
            return self.sessions[self.active_index]

    def get_session(self, index: int) -> Optional[TuiTaskSession]:
        with self._lock:
            return self.sessions.get(index)

    def list_sessions(self) -> List[TuiTaskSession]:
        with self._lock:
            return [self.sessions[i] for i in sorted(self.sessions.keys())]

    def create_session(self, *, title: str = "", switch: bool = True) -> Optional[TuiTaskSession]:
        with self._lock:
            if len(self.sessions) >= self.max_sessions:
                return None
            used = {s.session_key for s in self.sessions.values() if s.session_key}
            if self.primary_session_key:
                used.add(self.primary_session_key)
            idx = self._next_session_index
            while True:
                skey = f"tui-{idx}"
                idx += 1
                if skey not in used:
                    break
            self._next_session_index = idx
            sess = TuiTaskSession(
                index=idx - 1,
                session_key=skey,
                title=(title.strip()[:40] if title.strip() else f"会话 #{idx - 1}"),
            )
            self.sessions[sess.index] = sess
            if switch:
                self.active_index = sess.index
            return sess

    def switch_session(self, index: int) -> Optional[TuiTaskSession]:
        with self._lock:
            sess = self.sessions.get(index)
            if sess is None:
                return None
            self.active_index = index
            return sess

    def remove_session(self, index: int) -> Tuple[bool, str]:
        with self._lock:
            sess = self.sessions.get(index)
            if sess is None:
                return False, f"不存在会话 #{index}。"
            if sess.is_running:
                return False, f"会话 #{index} 仍在后台运行中，请先切回并中断后再关闭。"
            if len(self.sessions) > 1:
                self.sessions.pop(index, None)
                if self.active_index == index:
                    self.active_index = min(self.sessions.keys())
                return True, ""
            default_title = sess.session_key or ("主会话" if index == 1 else f"会话 #{index}")
            has_state = bool(
                sess.turn_count > 0
                or sess.conversation_id
                or sess.conversation_url
                or sess.transcript
                or sess.current_job is not None
                or (sess.title and sess.title != default_title)
            )
            if has_state:
                sess.title = default_title
                sess.turn_count = 0
                sess.conversation_id = ""
                sess.conversation_url = ""
                sess.transcript.clear()
                sess.history.clear()
                sess.current_job = None
                sess.web_phase = ""
                sess.web_synced = False
                return True, "reset"
            return False, "当前仅剩一个空白会话，无需删除。"

    def start_turn(
        self,
        session: TuiTaskSession,
        prompt: str,
        *,
        attached: bool = True,
    ) -> TurnJob:
        with self._lock:
            if session.is_running:
                raise RuntimeError(f"会话 #{session.index} 正在后台运行中")
            job_id = self._next_job_id
            self._next_job_id += 1
            if session.title in {"主会话", f"会话 #{session.index}", session.session_key}:
                raw_for_title = prompt or ""
                if raw_for_title.lower().startswith("/new "):
                    raw_for_title = raw_for_title[5:]
                snippet = " ".join(raw_for_title.split())[:36]
                if snippet and not snippet.startswith("/"):
                    session.title = snippet
            job = TurnJob(
                job_id=job_id,
                session_index=session.index,
                session_key=session.session_key,
                prompt=prompt,
                attached=attached,
            )
            session.current_job = job

        t = threading.Thread(
            target=self._run_sse_job,
            args=(session, job),
            daemon=True,
            name=f"gwb-tui-job-{job_id}",
        )
        job.thread = t
        t.start()
        return job

    def cancel_job(self, job: TurnJob) -> None:
        job.cancel_event.set()
        headers: Dict[str, str] = {}
        if self.token:
            headers["x-goog-api-key"] = self.token
        if job.session_key:
            headers["X-Bridge-Session"] = job.session_key
        try:
            with self._client_factory(headers) as cli:
                cli.post(
                    f"{self.base_url}/api/turn/stop",
                    json={"session_key": job.session_key},
                    timeout=3.0,
                )
        except Exception:
            pass

    def _finish_job(self, session: TuiTaskSession, job: TurnJob, status: str, *, error: str = "") -> None:
        """Finish a job and notify the callback exactly once."""
        job.finish(status, error=error)
        self._notify_job_finished(session, job)

    def _run_sse_job(self, session: TuiTaskSession, job: TurnJob) -> None:
        url = f"{self.base_url}/v1beta/models/gemini-web:streamGenerateContent?alt=sse"
        headers: Dict[str, str] = {"x-goog-api-key": self.token, "Content-Type": "application/json"}
        if job.session_key:
            headers["X-Bridge-Session"] = job.session_key
        # This task view replays the conversation from live Web state after /history, so the
        # server must not also print its own last-reply summary for the same turn.
        headers["X-Bridge-Full-Prompt"] = "0"
        payload = {"contents": [{"role": "user", "parts": [{"text": job.prompt}]}]}
        retry_delays = (0.6, 1.5)

        def _process_line(raw_line: str) -> None:
            line = raw_line.strip()
            if not line or not line.startswith("data:"):
                return
            try:
                frame = json.loads(line[5:].lstrip())
            except Exception:
                return
            for cand in frame.get("candidates") or []:
                for part in (cand.get("content") or {}).get("parts") or []:
                    txt = part.get("text")
                    if not txt:
                        continue
                    kind = "thought" if part.get("thought") else "answer"
                    job.push_event(kind, str(txt))

        try:
            with self._client_factory(headers) as cli:
                for attempt in range(len(retry_delays) + 1):
                    headers_received = False
                    try:
                        with cli.stream("POST", url, headers=headers, json=payload, timeout=None) as resp:
                            headers_received = True
                            if resp.status_code != 200:
                                err_body = resp.read().decode("utf-8", errors="replace")
                                self._finish_job(session, job, "error", error=f"HTTP {resp.status_code}: {err_body}")
                                return
                            buf = ""
                            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
                            for chunk_bytes in resp.iter_bytes(chunk_size=128):
                                if job.cancel_event.is_set():
                                    self._finish_job(session, job, "cancelled")
                                    return
                                if not chunk_bytes:
                                    continue
                                buf += decoder.decode(chunk_bytes, final=False)
                                while "\n" in buf:
                                    line, buf = buf.split("\n", 1)
                                    _process_line(line)
                            buf += decoder.decode(b"", final=True)
                            if buf.strip():
                                _process_line(buf)
                        break
                    except _TRANSIENT_ERRORS as exc:
                        if job.cancel_event.is_set():
                            self._finish_job(session, job, "cancelled")
                            return
                        if not headers_received and not job.events and attempt < len(retry_delays):
                            time.sleep(retry_delays[attempt])
                            continue
                        self._finish_job(session, job, "error", error=f"Bridge connection error: {exc}")
                        return
            if job.cancel_event.is_set():
                self._finish_job(session, job, "cancelled")
                return
            # The bridge reports turn-level failures (quota_limit / captcha / throttle /
            # upstream_error) as ordinary answer text with finishReason=STOP, so an
            # un-checked job would be recorded as "done" and the failure would be invisible to
            # whoever reads the job history.
            turn_err_code = detect_turn_error_code("".join(job.answer_chunks))
            if turn_err_code:
                self._finish_job(
                    session,
                    job,
                    "error",
                    error=f"Gemini Web Error ({turn_err_code})",
                )
                return
            stripped_prompt = (job.prompt or "").strip().lower()
            is_control_directive = stripped_prompt.split(None, 1)[0] in {
                "/history", "/chats", "/resume", "/models", "/model",
                "/thinking", "/mode", "/usage", "/download", "/files",
            } or stripped_prompt == "/new"
            with self._lock:
                if not is_control_directive:
                    session.turn_count += 1
                session.history.append(job)
            self._finish_job(session, job, "done")
        except Exception as exc:
            if job.cancel_event.is_set():
                self._finish_job(session, job, "cancelled")
            else:
                self._finish_job(session, job, "error", error=str(exc))

    def _notify_job_finished(self, session: TuiTaskSession, job: TurnJob) -> None:
        if callable(self._on_job_finished):
            try:
                self._on_job_finished(session, job)
            except Exception:
                pass

    def record_turn(
        self,
        session: TuiTaskSession,
        *,
        prompt: str,
        answer: str,
        thought_steps: Optional[List[str]] = None,
        elapsed_s: int = 0,
        status: str = "done",
        error: str = "",
        ts: Optional[float] = None,
    ) -> None:
        entry = normalize_transcript_entry(
            {
                "prompt": prompt,
                "answer": answer,
                "thought_steps": list(thought_steps or []),
                "elapsed_s": elapsed_s,
                "status": status,
                "error": error,
                "ts": ts if ts is not None else time.time(),
            }
        )
        if entry is None:
            return
        with self._lock:
            if session.transcript and _is_same_transcript_turn(session.transcript[-1], entry):
                session.transcript[-1] = entry
            else:
                session.transcript.append(entry)
            if len(session.transcript) > MAX_TRANSCRIPT_PER_SESSION:
                session.transcript = session.transcript[-MAX_TRANSCRIPT_PER_SESSION:]

    def to_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            sessions_out: List[Dict[str, Any]] = []
            for idx in sorted(self.sessions.keys()):
                sess = self.sessions[idx]
                entries: List[Dict[str, Any]] = []
                for raw_e in sess.transcript[-MAX_TRANSCRIPT_PER_SESSION:]:
                    norm = normalize_transcript_entry(raw_e)
                    if norm is not None:
                        entries.append(norm)
                # If a job finished in the background before being viewed on screen,
                # preserve its answer in the saved transcript so it is never lost on exit.
                job = sess.current_job
                if job is not None:
                    with job.cond:
                        j_status = job.status
                        j_unseen = job.unseen_done
                        j_events = list(job.events)
                        j_error = job.error
                        j_ans = job.answer_text
                        j_elapsed = job.elapsed_s
                else:
                    j_status, j_unseen, j_events, j_error, j_ans, j_elapsed = "", False, [], "", "", 0.0
                if job is not None and j_status in {"done", "error"} and j_unseen:
                    ans = j_ans
                    cand_preview = {"prompt": job.prompt, "answer": ans}
                    if not entries or not _is_same_transcript_turn(entries[-1], cand_preview):
                        norm = normalize_transcript_entry(
                            {
                                "prompt": job.prompt,
                                "answer": ans,
                                "thought_steps": [t for k, t in j_events if k == "thought"][:20],
                                "elapsed_s": j_elapsed,
                                "status": j_status,
                                "error": j_error,
                                "ts": time.time(),
                            }
                        )
                        if norm is not None:
                            entries.append(norm)
                            entries = entries[-MAX_TRANSCRIPT_PER_SESSION:]
                sessions_out.append(
                    {
                        "index": sess.index,
                        "session_key": sess.session_key,
                        "title": sess.title,
                        "turn_count": int(sess.turn_count or 0),
                        "conversation_id": sess.conversation_id,
                        "conversation_url": sess.conversation_url,
                        "transcript": entries,
                    }
                )
            return {
                "active_index": self.active_index,
                "next_session_index": self._next_session_index,
                "sessions": sessions_out,
            }

    def restore_from_snapshot(self, snapshot: Dict[str, Any]) -> bool:
        if not isinstance(snapshot, dict):
            return False
        raw_sessions = snapshot.get("sessions")
        if not isinstance(raw_sessions, list) or not raw_sessions:
            return False
        restored: Dict[int, TuiTaskSession] = {}
        max_idx = 1
        for item in raw_sessions:
            if not isinstance(item, dict):
                continue
            try:
                idx = int(item.get("index") or 0)
            except Exception:
                continue
            if idx < 1:
                continue
            max_idx = max(max_idx, idx)
            if idx == 1:
                skey = self.primary_session_key if self.primary_session_key else str(item.get("session_key") or "").strip()
                default_title = skey or "主会话"
            else:
                skey = str(item.get("session_key") or f"tui-{idx}").strip() or f"tui-{idx}"
                default_title = f"会话 #{idx}"
            title = str(item.get("title") or default_title).strip()[:40] or default_title
            try:
                turn_count = max(0, int(item.get("turn_count") or 0))
            except Exception:
                turn_count = 0
            transcript: List[Dict[str, Any]] = []
            for raw_e in (item.get("transcript") or [])[-MAX_TRANSCRIPT_PER_SESSION:]:
                norm = normalize_transcript_entry(raw_e)
                if norm is None:
                    continue
                # Older snapshots recorded one real turn several times: a prompt with an empty
                # reply followed by real content. Drop those shells unless they differ from the
                # nearest entry that does carry content.
                if norm.get("prompt") and not norm.get("answer") and not norm.get("error"):
                    duplicate = any(
                        prev.get("prompt") == norm.get("prompt")
                        and (prev.get("answer") or prev.get("error") or prev.get("thought_steps") or prev.get("tool_cards"))
                        for prev in transcript
                    ) or any(
                        later.get("prompt") == norm.get("prompt")
                        for later in [normalize_transcript_entry(x) for x in (item.get("transcript") or [])]
                        if later and (later.get("answer") or later.get("error") or later.get("thought_steps") or later.get("tool_cards"))
                    )
                    if duplicate:
                        continue
                transcript.append(norm)
            restored[idx] = TuiTaskSession(
                index=idx,
                session_key=skey,
                title=title,
                turn_count=turn_count,
                conversation_id=str(item.get("conversation_id") or "").strip(),
                conversation_url=str(item.get("conversation_url") or "").strip(),
                transcript=transcript,
            )
        if not restored:
            restored[1] = TuiTaskSession(
                index=1,
                session_key=self.primary_session_key,
                title=self.primary_session_key or "主会话",
            )
        with self._lock:
            self.sessions = restored
            fallback_idx = min(restored.keys())
            try:
                saved_active = int(snapshot.get("active_index") or fallback_idx)
            except Exception:
                saved_active = fallback_idx
            self.active_index = saved_active if saved_active in restored else fallback_idx
            try:
                saved_next = int(snapshot.get("next_session_index") or (max_idx + 1))
            except Exception:
                saved_next = max_idx + 1
            self._next_session_index = max(max_idx + 1, saved_next)
        return True

    @staticmethod
    def _is_generic_title(title: str) -> bool:
        t = str(title or "").strip()
        if not t:
            return True
        low = t.lower()
        return low in {"new chat", "untitled", "untitled chat", "新对话", "发起新对话", "主会话"}

    def reconcile_with_bridge(
        self,
        slots: Optional[List[Dict[str, Any]]] = None,
        *,
        primary_ext: Optional[Dict[str, Any]] = None,
        drop_stale_primary: bool = True,
    ) -> bool:
        """Reconcile local TUI task sessions strictly against live bridge slots and Web state."""
        changed = False
        slots_list = [s for s in (slots or []) if isinstance(s, dict)]
        slot_0: Optional[Dict[str, Any]] = None
        sec_by_key: Dict[str, Dict[str, Any]] = {}
        for s in slots_list:
            skey = str(s.get("session_key") or "").strip()
            if s.get("is_primary") or s.get("slot_id") == "slot_0" or skey in {"", "default"}:
                slot_0 = s
            elif skey:
                sec_by_key[skey] = s

        ext = primary_ext if isinstance(primary_ext, dict) else None
        ext_connected = bool(ext and ext.get("connected", True))

        with self._lock:
            # 1) Reconcile primary (default, session_key == "") session if present
            if not self.primary_session_key:
                primary_sess = next((s for s in self.sessions.values() if not s.session_key), None)
                if primary_sess is not None and not primary_sess.is_running:
                    live_cid = str((ext or {}).get("conversation_id") or (slot_0 or {}).get("conversation_id") or "").strip()
                    live_url = str((ext or {}).get("url") or (slot_0 or {}).get("url") or "").strip()
                    live_title = str((ext or {}).get("conversation_title") or (slot_0 or {}).get("conversation_title") or "").strip()
                    live_turns = int((slot_0 or {}).get("turn_count") or 0)
                    live_busy = bool((slot_0 or {}).get("busy"))

                    if live_cid or live_turns > 0 or live_busy:
                        if primary_sess.conversation_id and live_cid and primary_sess.conversation_id != live_cid:
                            primary_sess.transcript.clear()
                            primary_sess.current_job = None
                            changed = True
                        if live_cid and primary_sess.conversation_id != live_cid:
                            primary_sess.conversation_id = live_cid
                            changed = True
                        if live_url.startswith("https://gemini.google.com/") and primary_sess.conversation_url != live_url:
                            primary_sess.conversation_url = live_url
                            changed = True
                        if live_title and not self._is_generic_title(live_title):
                            clean_t = live_title[:40]
                            if primary_sess.title != clean_t:
                                primary_sess.title = clean_t
                                changed = True
                        if slot_0 is not None and (live_turns > 0 or primary_sess.conversation_id == live_cid):
                            if primary_sess.turn_count != live_turns:
                                primary_sess.turn_count = live_turns
                                changed = True
                    elif ext_connected:
                        # Live primary tab is confirmed empty/New Chat (no conversation_id, 0 turns, idle).
                        # Never keep a stale mismatched default historical task!
                        has_stale = bool(
                            primary_sess.conversation_id
                            or primary_sess.conversation_url
                            or primary_sess.turn_count > 0
                            or primary_sess.transcript
                            or primary_sess.title != "主会话"
                        )
                        if has_stale:
                            if drop_stale_primary and len(self.sessions) > 1 and self.active_index != primary_sess.index:
                                self.sessions.pop(primary_sess.index, None)
                                changed = True
                            else:
                                primary_sess.title = "主会话"
                                primary_sess.turn_count = 0
                                primary_sess.conversation_id = ""
                                primary_sess.conversation_url = ""
                                primary_sess.transcript.clear()
                                primary_sess.current_job = None
                                primary_sess.web_phase = "empty"
                                changed = True

            # 2) Reconcile secondary sessions against live bridge slots
            known_keys = {s.session_key for s in self.sessions.values() if s.session_key}
            for sess in list(self.sessions.values()):
                if not sess.session_key or sess.is_running:
                    continue
                sinfo = sec_by_key.get(sess.session_key)
                if not sinfo:
                    continue
                scid = str(sinfo.get("conversation_id") or "").strip()
                surl = str(sinfo.get("url") or "").strip()
                stitle = str(sinfo.get("conversation_title") or "").strip()
                sturns = int(sinfo.get("turn_count") or 0)
                if sess.conversation_id and scid and sess.conversation_id != scid:
                    sess.transcript.clear()
                    sess.current_job = None
                    changed = True
                if scid and sess.conversation_id != scid:
                    sess.conversation_id = scid
                    changed = True
                if surl.startswith("https://gemini.google.com/") and sess.conversation_url != surl:
                    sess.conversation_url = surl
                    changed = True
                if stitle and not self._is_generic_title(stitle):
                    clean_st = stitle[:40]
                    if sess.title != clean_st:
                        sess.title = clean_st
                        changed = True
                if sturns > 0 and sess.turn_count != sturns:
                    sess.turn_count = sturns
                    changed = True

            # 3) Discover any live secondary bridge slots not yet tracked in primary TUI
            if not self.primary_session_key:
                for skey, sinfo in sec_by_key.items():
                    if skey in known_keys:
                        continue
                    if len(self.sessions) >= self.max_sessions:
                        break
                    idx = self._next_session_index
                    while idx in self.sessions:
                        idx += 1
                    self._next_session_index = idx + 1
                    stitle = str(sinfo.get("conversation_title") or "").strip()
                    title = stitle[:40] if (stitle and not self._is_generic_title(stitle)) else skey[:40]
                    self.sessions[idx] = TuiTaskSession(
                        index=idx,
                        session_key=skey,
                        title=title,
                        turn_count=int(sinfo.get("turn_count") or 0),
                        conversation_id=str(sinfo.get("conversation_id") or "").strip(),
                        conversation_url=str(sinfo.get("url") or "").strip(),
                    )
                    known_keys.add(skey)
                    changed = True

            if self.sessions and self.active_index not in self.sessions:
                self.active_index = min(self.sessions.keys())
                changed = True
        return changed

    def apply_web_snapshot(self, session: TuiTaskSession, report: Dict[str, Any]) -> bool:
        """Strictly 1-to-1 synchronize a TUI session's metadata and transcript from a live Web /api/progress report."""
        if not isinstance(report, dict) or not report.get("ok"):
            return False
        source = str(report.get("source") or "").strip()
        if source not in {"active_tab", "slot_tab", "open_tab", "rpc", "temp_tab"}:
            return False
        conv = report.get("conversation") if isinstance(report.get("conversation"), dict) else {}
        dom = report.get("dom") if isinstance(report.get("dom"), dict) else {}
        phase = str(report.get("phase") or "").strip()
        raw_turns = report.get("turns")

        cid = str(conv.get("id") or "").strip()
        url = str(conv.get("url") or "").strip()
        title = str(conv.get("title") or "").strip()
        user_turns = int(dom.get("user_turn_count") or 0)
        page_err = str(dom.get("page_error") or "").strip()

        new_entries: List[Dict[str, Any]] = []
        if isinstance(raw_turns, list):
            for t in raw_turns:
                if not isinstance(t, dict):
                    continue
                thought_raw = str(t.get("thought") or "").strip()
                thought_hdr = str(t.get("thought_header") or "").strip()
                steps = [ln.strip() for ln in thought_raw.splitlines() if ln.strip()][:60]
                if not steps and thought_hdr:
                    steps = [thought_hdr]
                t_status = str(t.get("status") or "done").strip().lower()
                if t_status == "completed":
                    t_status = "done"
                entry = normalize_transcript_entry(
                    {
                        "prompt": str(t.get("user_prompt") or ""),
                        "answer": str(t.get("assistant_reply") or ""),
                        "thought_steps": steps,
                        "thought_header": thought_hdr,
                        "generated_files": list(t.get("generated_files") or []),
                        "has_images": int(t.get("has_images") or 0),
                        "tool_cards": list(t.get("tool_cards") or []),
                        "elapsed_s": 0,
                        "status": t_status,
                        "error": page_err if t_status == "error" else "",
                        "ts": time.time(),
                    }
                )
                if entry is not None:
                    if new_entries and _is_same_transcript_turn(new_entries[-1], entry):
                        new_entries[-1] = entry
                    else:
                        new_entries.append(entry)

        with self._lock:
            session.conversation_id = cid
            session.conversation_url = url if url.startswith("https://gemini.google.com/") else ""
            if title and not self._is_generic_title(title):
                session.title = title[:40]
            elif phase == "empty" and not cid:
                session.title = session.session_key or ("主会话" if session.index == 1 else f"会话 #{session.index}")
            if isinstance(raw_turns, list):
                session.transcript = new_entries[-MAX_TRANSCRIPT_PER_SESSION:]
                session.turn_count = max(user_turns, len(new_entries)) if (user_turns > 0 or new_entries) else 0
            elif phase == "empty" and not cid and user_turns == 0:
                session.transcript = []
                session.turn_count = 0
            elif user_turns > 0:
                session.turn_count = user_turns
            session.web_phase = phase
            session.web_synced = True
        return True

    def has_running_jobs(self) -> bool:
        return any(sess.is_running for sess in self.sessions.values())

    def cancel_all(self) -> None:
        for sess in list(self.sessions.values()):
            job = sess.current_job
            if job and job.status == "running":
                self.cancel_job(job)

    def background_badge(self) -> str:
        """Compact summary of other sessions (running or with unread completed output)."""
        bits: List[str] = []
        for sess in self.list_sessions():
            if sess.index == self.active_index:
                if sess.is_running and sess.current_job:
                    bits.append(f"#{sess.index} 运行中({sess.current_job.elapsed_s}s)")
                continue
            if sess.is_running and sess.current_job:
                bits.append(f"#{sess.index} 运行中({sess.current_job.elapsed_s}s)")
            elif sess.has_unseen_result and sess.current_job:
                mark = "✓已完成" if sess.current_job.status == "done" else "✗出错"
                bits.append(f"#{sess.index} {mark}")
        return " · ".join(bits)

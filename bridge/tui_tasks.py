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
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx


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
            self.status = status
            self.error = error
            self.finished_at = time.monotonic()
            if not self.attached and status in {"done", "error"}:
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
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.max_sessions = max(1, min(6, int(max_sessions)))
        self._client_factory = client_factory or _default_client_factory
        self._next_job_id = 1
        self._next_session_index = 2
        self._lock = threading.Lock()
        first_title = primary_session_key or "主会话"
        self.sessions: Dict[int, TuiTaskSession] = {
            1: TuiTaskSession(index=1, session_key=primary_session_key, title=first_title)
        }
        self.active_index: int = 1

    @property
    def active_session(self) -> TuiTaskSession:
        return self.sessions[self.active_index]

    def get_session(self, index: int) -> Optional[TuiTaskSession]:
        return self.sessions.get(index)

    def list_sessions(self) -> List[TuiTaskSession]:
        return [self.sessions[i] for i in sorted(self.sessions.keys())]

    def create_session(self, *, title: str = "", switch: bool = True) -> TuiTaskSession:
        with self._lock:
            idx = self._next_session_index
            self._next_session_index += 1
            skey = f"tui-{idx}"
            sess = TuiTaskSession(
                index=idx,
                session_key=skey,
                title=(title.strip()[:40] if title.strip() else f"会话 #{idx}"),
            )
            self.sessions[idx] = sess
            if switch:
                self.active_index = idx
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
            if index == 1:
                return False, "不能关闭主会话 #1。"
            sess = self.sessions.get(index)
            if sess is None:
                return False, f"不存在会话 #{index}。"
            if sess.is_running:
                return False, f"会话 #{index} 仍在后台运行中，请先切回并中断后再关闭。"
            self.sessions.pop(index, None)
            if self.active_index == index:
                self.active_index = 1
            return True, ""

    def start_turn(
        self,
        session: TuiTaskSession,
        prompt: str,
        *,
        attached: bool = True,
    ) -> TurnJob:
        if session.is_running:
            raise RuntimeError(f"会话 #{session.index} 正在后台运行中")
        with self._lock:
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

    def _run_sse_job(self, session: TuiTaskSession, job: TurnJob) -> None:
        url = f"{self.base_url}/v1beta/models/gemini-web:streamGenerateContent?alt=sse"
        headers: Dict[str, str] = {"x-goog-api-key": self.token, "Content-Type": "application/json"}
        if job.session_key:
            headers["X-Bridge-Session"] = job.session_key
        payload = {"contents": [{"role": "user", "parts": [{"text": job.prompt}]}]}
        retry_delays = (0.6, 1.5)

        def _process_line(raw_line: str) -> None:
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
                                job.finish("error", error=f"HTTP {resp.status_code}: {err_body}")
                                return
                            buf = ""
                            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
                            for chunk_bytes in resp.iter_bytes(chunk_size=128):
                                if job.cancel_event.is_set():
                                    job.finish("cancelled")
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
                            job.finish("cancelled")
                            return
                        if not headers_received and not job.events and attempt < len(retry_delays):
                            time.sleep(retry_delays[attempt])
                            continue
                        job.finish("error", error=f"Bridge connection error: {exc}")
                        return
            if job.cancel_event.is_set():
                job.finish("cancelled")
                return
            session.turn_count += 1
            session.history.append(job)
            job.finish("done")
        except Exception as exc:
            if job.cancel_event.is_set():
                job.finish("cancelled")
            else:
                job.finish("error", error=str(exc))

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

"""Local FastAPI bridge server: Gemini v1beta API <-> Chrome Extension WS <-> Companion GUI."""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import logging
import mimetypes
import os
import re
import secrets
import shlex
import subprocess
import sys
import time
import uuid
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from bridge.gemini_sse import (
    DEFAULT_MODELS,
    MAX_ATTACH_BYTES,
    build_gemini_chunk,
    estimate_tokens,
    extract_latest_user_turn,
    format_sse_frame,
    parse_slash_directive,
)
from bridge.core.auth import (
    COMPANION_COOKIE_NAME,
    derive_companion_session_token,
    enforce_api_write_guard,
    enforce_read_api_auth,
    extract_request_token,
    has_valid_bridge_credentials,
    is_strict_local_auth_enabled,
    should_issue_companion_cookie,
    verify_bridge_auth,
)
from bridge.core.formatting import (
    _close_unbalanced_fences,
    _format_bytes,
    _parse_download_selector,
    _parse_progress_args,
    format_progress_markdown,
)
from bridge.core.models import (
    _CONV_ID_RE,
    _GENERIC_CONV_TITLE_RE,
    ExtensionConnection,
    SessionMetrics,
    _extract_conv_id,
    _reset_extension_to_new_chat,
    _update_extension_conversation_meta,
)
from bridge.media_store import IMAGE_EXTS, OPENABLE_MEDIA_EXTS, MediaStore
from bridge.routes.media_stream import build_media_stream_router
from bridge.slot_pool import SlotPool, SlotState, normalize_session_key
from bridge.features.updater import (
    APP_VERSION as BRIDGE_VERSION,
    MIN_EXTENSION_VERSION,
    check_for_updates,
    is_extension_outdated,
    read_cached_update_status,
)
from bridge.turn_errors import format_turn_error
from bridge.protocols.openai_chat import (
    build_openai_chat_completion,
    build_openai_models_response,
    build_openai_stream_chunk,
    format_openai_sse_done,
    format_openai_sse_frame,
    openai_chat_to_gemini_body,
)

PROJECT_ROOT = Path(os.environ.get("GEMINI_BRIDGE_ROOT", Path(__file__).resolve().parent.parent)).resolve()
CONFIG_PATH = PROJECT_ROOT / "config.json"
SECRETS_PATH = PROJECT_ROOT / "secrets.json"
MEDIA_DIR = PROJECT_ROOT / "media"
HANDOFFS_DIR = PROJECT_ROOT / "handoffs"
LOGS_DIR = PROJECT_ROOT / "logs"
PROFILES_DIR = PROJECT_ROOT / "profiles"
USAGE_LEDGER_PATH = LOGS_DIR / "usage.jsonl"
STATIC_DIR = Path(__file__).resolve().parent / "static"

# Upper bound on attachments for a single Companion turn. Gemini's composer
# degrades past a handful of files, and every one is carried as base64 over the
# extension WebSocket.
MAX_ATTACHMENTS_PER_TURN = 10

LOGS_DIR.mkdir(parents=True, exist_ok=True)
HANDOFFS_DIR.mkdir(parents=True, exist_ok=True)
MEDIA_DIR.mkdir(parents=True, exist_ok=True)
PROFILES_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("gemini_bridge")


def load_or_create_token() -> str:
    if SECRETS_PATH.exists():
        try:
            data = json.loads(SECRETS_PATH.read_text(encoding="utf-8"))
            tok = data.get("bridge_token")
            if isinstance(tok, str) and tok.strip():
                return tok.strip()
        except Exception:
            pass
    tok = "gwb_" + secrets.token_urlsafe(32)
    payload = json.dumps({"bridge_token": tok}, indent=2) + "\n"
    try:
        fd = os.open(str(SECRETS_PATH), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
    except OSError:
        SECRETS_PATH.write_text(payload, encoding="utf-8")
        try:
            os.chmod(SECRETS_PATH, 0o600)
        except OSError:
            pass
    return tok


def load_config() -> Dict[str, Any]:
    if CONFIG_PATH.exists():
        try:
            return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Failed to parse config.json, using defaults: %s", exc)
    return {
        "host": "127.0.0.1",
        "port": 18765,
        "profiles": {
            "root_dir": str(PROFILES_DIR),
            "active": "default",
            "items": {
                "default": {
                    "label": "Main Account",
                }
            },
        },
        "extra_prefix": {
            "text": "",
            "scope": "first_turn",
        },
        "media": {"auto_open_image": False, "min_capture_px": 128},
        "stream": {"settle_ms": 1000, "turn_timeout_s": 3600},
        # Only the manual handoff prompt lives here now; the context-usage guard
        # (thresholds, meter, automatic "run /handoff" nag) was removed.
        "handoff": {
            "prompt": (
                "Summarize our current session into a compact handoff brief (<1200 words) for a fresh chat: "
                "1) Goal & constraints, 2) Completed actions & verified facts (exact paths/hosts/ports), "
                "3) Pending items & open errors, 4) Immediate next step. Do not call any tools."
            ),
        },
    }


def save_config(cfg: Dict[str, Any]) -> None:
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


class BridgeState:
    def __init__(self) -> None:
        self.token: str = load_or_create_token()
        self.config: Dict[str, Any] = load_config()
        media_host = str(self.config.get("host") or "127.0.0.1")
        media_port = int(self.config.get("port") or 18765)
        self.media_store = MediaStore(MEDIA_DIR, base_http_url=f"http://{media_host}:{media_port}")
        self.turn_lock = asyncio.Lock()
        self.download_lock = asyncio.Lock()
        # Serializes extension accept/evict so two handshakes cannot both register while one
        # is awaiting WebSocket.close().
        self.extension_connect_lock = asyncio.Lock()
        self.extensions: Dict[str, ExtensionConnection] = {}
        self.companions: List[WebSocket] = []
        self.session = SessionMetrics()
        self.active_turn_queues: Dict[str, asyncio.Queue[Dict[str, Any]]] = {}
        self.pending_requests: Dict[str, asyncio.Future[Dict[str, Any]]] = {}
        self.pending_request_owners: Dict[str, str] = {}
        self.official_usage: Dict[str, Dict[str, Any]] = {}  # profile_id -> usage dict
        self.quota_notices: Dict[str, Dict[str, Any]] = {}  # profile_id -> notice dict
        self.active_turn: Optional[Dict[str, Any]] = None
        self.last_turn_summary: Optional[Dict[str, Any]] = None
        self.started_at: float = time.time()
        self.browser_windows_visible: bool = False
        pool_cfg = self.config.get("pool") or {}
        self.slot_pool = SlotPool(
            primary_lock=self.turn_lock,
            primary_session=self.session,
            session_factory=SessionMetrics,
            max_slots=int(pool_cfg.get("max_slots") or 3),
            idle_ttl_s=float(pool_cfg.get("idle_ttl_s") or 600.0),
            bindings_path=None if os.environ.get("PYTEST_CURRENT_TEST") else (LOGS_DIR / "session_bindings.json"),
        )

    def active_turn_snapshot(self) -> Optional[Dict[str, Any]]:
        cur = self.active_turn
        if not cur:
            return None
        snap = dict(cur)
        snap["elapsed_s"] = round(max(0.0, time.time() - float(cur.get("started_at") or time.time())), 1)
        return snap

    def active_profile_id(self) -> str:
        return str((self.config.get("profiles") or {}).get("active") or "default")

    def get_active_extension(self) -> Optional[ExtensionConnection]:
        if not self.extensions:
            return None
        target_profile = self.active_profile_id()
        # Never fall back to another account's extension when the selected profile is offline.
        matching = [c for c in self.extensions.values() if c.profile_id == target_profile]
        if not matching:
            return None
        matching.sort(key=lambda c: (c.editor_ready, bool(c.url), c.last_seen), reverse=True)
        return matching[0]

    def resolve_prefix_settings(self) -> Dict[str, Any]:
        """User-supplied text prepended to the first (or every) prompt.

        This used to also carry MCP "@AppName" chip settings; local-shell-mcp is
        no longer supported, so only the free-form extra prefix remains.
        """
        cfg = dict(self.config.get("extra_prefix") or {})
        return {
            "text": str(cfg.get("text") or ""),
            "scope": str(cfg.get("scope") or "first_turn"),
        }

    def record_usage_event(
        self,
        profile_id: str,
        model_label: str,
        tool_cards: int,
        est_in: int,
        est_out: int,
    ) -> None:
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "profile_id": profile_id or "default",
            "model_label": model_label or "Unknown",
            "turns": 1,
            "tool_cards": int(tool_cards),
            "est_in_tokens": int(est_in),
            "est_out_tokens": int(est_out),
        }
        try:
            with USAGE_LEDGER_PATH.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception as exc:
            logger.warning("Failed to append usage.jsonl: %s", exc)

    def summarize_usage(self, profile_id: Optional[str] = None) -> Dict[str, Any]:
        pid = profile_id or self.active_profile_id()
        now_utc = datetime.now(timezone.utc)
        cutoff_5h = now_utc - timedelta(hours=5)
        today_local = datetime.now().date()

        rolling_5h = {"turns": 0, "tool_cards": 0, "est_tokens": 0, "by_model": {}}
        today = {"turns": 0, "tool_cards": 0, "est_tokens": 0, "by_model": {}}

        if USAGE_LEDGER_PATH.exists():
            try:
                for line in USAGE_LEDGER_PATH.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except (json.JSONDecodeError, ValueError):
                        continue
                    if not isinstance(ev, dict) or ev.get("profile_id") != pid:
                        continue
                    ts_str = ev.get("ts")
                    if not ts_str:
                        continue
                    try:
                        dt = datetime.fromisoformat(str(ts_str).replace("Z", "+00:00"))
                    except ValueError:
                        continue
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    model = ev.get("model_label") or "Unknown"
                    turns = int(ev.get("turns") or 1)
                    tools = int(ev.get("tool_cards") or 0)
                    toks = int(ev.get("est_in_tokens") or 0) + int(ev.get("est_out_tokens") or 0)

                    if dt >= cutoff_5h:
                        rolling_5h["turns"] += turns
                        rolling_5h["tool_cards"] += tools
                        rolling_5h["est_tokens"] += toks
                        bm = rolling_5h["by_model"].setdefault(model, {"turns": 0, "tool_cards": 0, "est_tokens": 0})
                        bm["turns"] += turns
                        bm["tool_cards"] += tools
                        bm["est_tokens"] += toks

                    if dt.astimezone().date() == today_local:
                        today["turns"] += turns
                        today["tool_cards"] += tools
                        today["est_tokens"] += toks
                        bm2 = today["by_model"].setdefault(model, {"turns": 0, "tool_cards": 0, "est_tokens": 0})
                        bm2["turns"] += turns
                        bm2["tool_cards"] += tools
                        bm2["est_tokens"] += toks
            except Exception as exc:
                logger.warning("Usage ledger read error: %s", exc)

        return {
            "profile_id": pid,
            "official": self.official_usage.get(pid),
            "quota_notice": self.quota_notices.get(pid),
            "rolling_5h": rolling_5h,
            "today": today,
        }

    def snapshot(self) -> Dict[str, Any]:
        ext = self.get_active_extension()
        cached_update = read_cached_update_status(
            PROJECT_ROOT,
            current_version=BRIDGE_VERSION,
            config=self.config,
        )
        ext_outdated = bool(ext and is_extension_outdated(ext.version, MIN_EXTENSION_VERSION))

        return {
            "ok": True,
            "bridge_version": BRIDGE_VERSION,
            "min_extension_version": MIN_EXTENSION_VERSION,
            "extension_outdated": ext_outdated,
            "update": cached_update.to_dict() if cached_update else None,
            "uptime_s": int(time.time() - self.started_at),
            "active_profile": self.active_profile_id(),
            "extension_connected": ext is not None,
            "connected_extensions": [
                {
                    "client_id": c.client_id,
                    "profile_id": c.profile_id,
                    "url": c.url,
                    "active_model": c.active_model,
                    "conversation_id": getattr(c, "conversation_id", ""),
                    "conversation_title": getattr(c, "conversation_title", ""),
                    "is_new_chat": getattr(c, "is_new_chat", True),
                    "editor_ready": c.editor_ready,
                }
                for c in self.extensions.values()
            ],
            "extension": (
                {
                    "client_id": ext.client_id,
                    "profile_id": ext.profile_id,
                    "version": ext.version,
                    "tab_id": ext.tab_id,
                    "url": ext.url,
                    "active_model": ext.active_model,
                    "thinking_level": ext.thinking_level,
                    "available_models": ext.available_models,
                    "available_thinking_levels": ext.available_thinking_levels,
                    "chat_mode": ext.chat_mode,
                    "conversation_id": getattr(ext, "conversation_id", ""),
                    "conversation_title": getattr(ext, "conversation_title", ""),
                    "is_new_chat": getattr(ext, "is_new_chat", True),
                    "aa_stats": ext.aa_stats,
                    "editor_ready": ext.editor_ready,
                }
                if ext
                else None
            ),
            "config": self.config,
            "session": {
                "turn_count": self.session.turn_count,
                "tool_card_count": self.session.tool_card_count,
                "est_input_tokens": self.session.est_input_tokens,
                "est_output_tokens": self.session.est_output_tokens,
                "has_pending_handoff": bool(self.session.pending_handoff_brief),
                "last_handoff_path": self.session.last_handoff_path,
                "busy": self.turn_lock.locked(),
            },
            "slots": (self.slot_pool.sync_primary_refs(self.turn_lock, self.session) or self.slot_pool.snapshot()),
            "active_turn": self.active_turn_snapshot(),
            "last_turn_summary": dict(self.last_turn_summary) if self.last_turn_summary else None,
            "usage": self.summarize_usage(),
            "media_count": len(self.media_store.list_media()),
        }

    async def broadcast_companion(self, payload: Dict[str, Any]) -> None:
        if not self.companions:
            return
        dead: List[WebSocket] = []
        raw = json.dumps(payload, ensure_ascii=False)
        for ws in list(self.companions):
            try:
                await ws.send_text(raw)
            except Exception:
                dead.append(ws)
        for ws in dead:
            if ws in self.companions:
                self.companions.remove(ws)

    async def wait_for_extension(
        self,
        timeout_s: float = 5.0,
        profile_id: Optional[str] = None,
        exclude_client_id: Optional[str] = None,
    ) -> Optional[ExtensionConnection]:
        deadline = time.monotonic() + max(0.0, timeout_s)
        target_profile = profile_id or self.active_profile_id()
        while True:
            matching = [
                c
                for c in self.extensions.values()
                if c.profile_id == target_profile
                and (not exclude_client_id or c.client_id != exclude_client_id)
            ]
            if matching:
                matching.sort(key=lambda c: (c.editor_ready, bool(c.url), c.last_seen), reverse=True)
                return matching[0]
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            await asyncio.sleep(min(0.25, remaining))

    async def send_ext_request(
        self,
        ext: ExtensionConnection,
        message: Dict[str, Any],
        timeout_s: float = 25.0,
    ) -> Dict[str, Any]:
        safe_retry_types = {
            "LIST_CONVERSATIONS",
            "INSPECT_CONVERSATION_PROGRESS",
            "LIST_MODELS",
            "GET_STATUS",
            "OPEN_CONVERSATION",
            "LIST_GENERATED_FILES",
        }
        mtype = str(message.get("type") or "")
        attempts = 2 if mtype in safe_retry_types else 1
        current_ext = ext
        last_exc: Optional[BaseException] = None

        for attempt in range(attempts):
            req_id = "req_" + uuid.uuid4().hex[:10]
            payload = dict(message)
            payload["requestId"] = req_id
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[Dict[str, Any]] = loop.create_future()
            self.pending_requests[req_id] = fut
            self.pending_request_owners[req_id] = current_ext.client_id
            try:
                logger.info("WS -> ext (%s): type=%s req=%s", current_ext.client_id, mtype, req_id)
                await current_ext.ws.send_text(json.dumps(payload, ensure_ascii=False))
                return await asyncio.wait_for(fut, timeout=timeout_s)
            except (ConnectionError, WebSocketDisconnect, RuntimeError) as exc:
                last_exc = exc
                if attempt + 1 >= attempts:
                    raise
                logger.info("Transient WS error on %s (%s); waiting briefly for extension reconnect...", mtype, exc)
                rebound = await self.wait_for_extension(
                    timeout_s=min(5.0, timeout_s / 2),
                    profile_id=current_ext.profile_id,
                    exclude_client_id=current_ext.client_id,
                )
                if rebound is None:
                    raise
                current_ext = rebound
            finally:
                self.pending_requests.pop(req_id, None)
                self.pending_request_owners.pop(req_id, None)
        if last_exc is not None:
            raise last_exc
        raise ConnectionError("Extension request failed without response")


state = BridgeState()


@asynccontextmanager
async def _app_lifespan(_app: FastAPI):
    async def _periodic_usage_loop() -> None:
        while True:
            interval = int((state.config.get("usage") or {}).get("auto_sync_interval_s") or 300)
            await asyncio.sleep(max(60, interval))
            ext = state.get_active_extension()
            if not ext or state.turn_lock.locked():
                continue
            try:
                logger.info("Periodic auto-sync of official Usage limits...")
                await state.send_ext_request(ext, {"type": "FETCH_OFFICIAL_USAGE"}, timeout_s=35.0)
            except Exception as exc:
                logger.debug("Periodic auto usage sync skipped: %s", exc)

    async def _periodic_slot_reap_loop() -> None:
        while True:
            await asyncio.sleep(60)
            idle_slots = state.slot_pool.find_idle_secondary_slots()
            if not idle_slots:
                continue
            ext = state.get_active_extension()
            for slot in idle_slots:
                # Claim the slot lock first: checking `slot.busy` and closing later lets a new
                # turn acquire the slot in between, and its fresh window would be killed.
                if not state.slot_pool.try_claim_for_reap(slot):
                    continue
                try:
                    if ext is not None and (slot.window_id or slot.tab_id):
                        try:
                            await state.send_ext_request(
                                ext,
                                {
                                    "type": "CLOSE_SLOT_WINDOW",
                                    "slotId": slot.slot_id,
                                    "windowId": slot.window_id,
                                    "tabId": slot.tab_id,
                                },
                                timeout_s=10.0,
                            )
                        except Exception as exc:
                            logger.debug("Idle slot %s close skipped: %s", slot.slot_id, exc)
                    state.slot_pool.release_secondary_slot(slot.slot_id, claimed=True)
                    logger.info("Reclaimed idle background slot %s (session=%s)", slot.slot_id, slot.session_key)
                except Exception as exc:  # pragma: no cover - defensive
                    logger.debug("Idle slot %s reap failed: %s", slot.slot_id, exc)
                finally:
                    if slot.slot_id in state.slot_pool.slots:
                        state.slot_pool.finish_reap_claim(slot)

    usage_task = asyncio.create_task(_periodic_usage_loop())
    reap_task = asyncio.create_task(_periodic_slot_reap_loop())
    from bridge import wsl_proc
    if wsl_proc.is_wsl():
        wsl_proc.get_win_worker().warm_up_async()
    try:
        yield
    finally:
        usage_task.cancel()
        reap_task.cancel()
        with suppress(asyncio.CancelledError):
            await usage_task
        with suppress(asyncio.CancelledError):
            await reap_task


app = FastAPI(title="Gemini Web Local Bridge", version="1.0.0", lifespan=_app_lifespan)


# CORS alone does not stop a cross-origin web page from POSTing to localhost.
# Restrict browser-originated control requests to this bridge's own Companion UI.
def _companion_origins() -> List[str]:
    port = int(state.config.get("port") or 18765)
    origins = [
        f"http://127.0.0.1:{port}",
        f"http://localhost:{port}",
        f"http://[::1]:{port}",
    ]
    cfg_host = str(state.config.get("host") or "").strip().lower()
    if cfg_host and cfg_host not in {"127.0.0.1", "localhost", "::1", "0.0.0.0", "::"}:
        origins.append(f"http://{cfg_host}:{port}")
    return origins


def _trusted_companion_origin(origin: str, request_host: str = "") -> bool:
    if origin in _companion_origins():
        return True
    if request_host:
        try:
            parsed = urlparse(origin)
            if parsed.scheme in {"http", "https"} and parsed.netloc.lower() == request_host.strip().lower():
                return True
        except Exception:
            pass
    return False


def has_valid_bridge_credentials_ws(ws: WebSocket, expected_token: str) -> bool:
    """WebSocket flavour of has_valid_bridge_credentials (headers + ?token= query + cookie)."""
    if not expected_token:
        return False
    supplied = (ws.headers.get("x-goog-api-key") or "").strip()
    if not supplied:
        auth = ws.headers.get("authorization") or ""
        if auth.lower().startswith("bearer "):
            supplied = auth[7:].strip()
    if not supplied:
        supplied = (ws.query_params.get("token") or "").strip()
    if supplied and hmac.compare_digest(supplied, expected_token):
        return True
    cookie_val = (ws.cookies.get(COMPANION_COOKIE_NAME) or "").strip()
    if cookie_val:
        return hmac.compare_digest(cookie_val, derive_companion_session_token(expected_token))
    return False


@app.middleware("http")
async def restrict_browser_control_origins(request: Request, call_next):
    path = request.url.path
    origin = request.headers.get("origin")
    req_host = (request.headers.get("host") or "").strip()
    is_authed = has_valid_bridge_credentials(request, state.token)
    # DNS-rebinding defense for unauthenticated local reads/writes on /api/* and /media/*
    if (path.startswith("/api/") or path.startswith("/media/")) and not is_authed:
        from bridge.core.auth import _is_loopback_host_header
        if not is_strict_local_auth_enabled(state.config) and not _is_loopback_host_header(request):
            return JSONResponse({"detail": "Untrusted Host header."}, status_code=403)
    if path.startswith("/api/") and origin:
        trusted = _trusted_companion_origin(origin, req_host if is_authed else "")
        if not trusted:
            # 允许已携带有效桥接凭证的 Chrome 扩展向 /api/media/stream 执行二进制流上传
            if (
                path == "/api/media/stream"
                and origin.startswith("chrome-extension://")
                and is_authed
            ):
                return await call_next(request)
            return JSONResponse({"detail": "Untrusted browser origin."}, status_code=403)
    return await call_next(request)




app.add_middleware(
    CORSMiddleware,
    allow_origins=_companion_origins(),
    allow_methods=["*"],
    allow_headers=["*"],
)

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

app.include_router(build_media_stream_router(lambda: state))


@app.middleware("http")
async def _unified_api_write_guard(request: Request, call_next: Any) -> Any:
    if request.url.path.startswith("/api/") and request.method.upper() not in {"GET", "HEAD", "OPTIONS"}:
        try:
            enforce_api_write_guard(request, state.token, state.config)
        except HTTPException as exc:
            return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
    return await call_next(request)


def verify_api_auth(request: Request) -> None:
    verify_bridge_auth(request, state.token)


def format_status_markdown() -> str:
    snap = state.snapshot()
    ext = snap["extension"]
    sess = snap["session"]
    usage = snap["usage"]
    official = usage.get("official") or {}
    r5 = usage["rolling_5h"]
    td = usage["today"]
    notice = usage.get("quota_notice")

    lines = [
        "### Gemini Web Bridge Status",
        f"- **Bridge**: healthy (`127.0.0.1:{state.config.get('port', 18765)}`, uptime {snap['uptime_s']}s)",
        f"- **Extension WS**: {'connected' if snap['extension_connected'] else 'DISCONNECTED'}",
        f"- **Active Profile**: `{snap['active_profile']}`",
        f"- **Active Gemini Web Model**: `{(ext or {}).get('active_model') or 'Unknown'}` | **Thinking Level**: `{(ext or {}).get('thinking_level') or 'Default'}` | **Mode**: `{(ext or {}).get('chat_mode') or 'Chat'}`",
        f"- **Active Tab**: `{(ext or {}).get('url') or 'None'}`",

        f"- **Session**: {sess['turn_count']} turns, {sess['tool_card_count']} tool cards",
        f"- **Local Ledger**: 5h={r5['turns']} turns / ~{r5['est_tokens']:,} tok | Today={td['turns']} turns / ~{td['est_tokens']:,} tok",
    ]
    if official.get("currentPct") is not None or official.get("weeklyPct") is not None:
        lines.append(
            f"- **Official Usage Limits**: Current={official.get('currentPct', '?')}% ({official.get('currentReset') or 'n/a'}) | "
            f"Weekly={official.get('weeklyPct', '?')}% ({official.get('weeklyReset') or 'n/a'})"
        )
    if notice:
        lines.append(f"- **Quota Notice**: {notice.get('message')}")
    aa = (ext or {}).get("aa_stats") or {}
    lines.append(
        f"- **Always Allow Clicks**: today={aa.get('todayClicks', 0)}, total={aa.get('totalClicks', 0)} | **Saved Media**: {snap['media_count']}"
    )
    return "\n".join(lines)


def format_usage_markdown(official_override: Optional[Dict[str, Any]] = None) -> str:
    usage = state.summarize_usage()
    off = official_override or usage.get("official") or {}
    r5 = usage["rolling_5h"]
    td = usage["today"]
    notice = usage.get("quota_notice")

    lines = [f"### Usage Report (`profile={usage['profile_id']}`)"]
    if off and (off.get("currentPct") is not None or off.get("weeklyPct") is not None):
        lines.append("#### Official Gemini Web Usage Limits")
        cur_pct = f"{off['currentPct']}% used" if off.get("currentPct") is not None else "n/a"
        wk_pct = f"{off['weeklyPct']}% used" if off.get("weeklyPct") is not None else "n/a"
        lines.append(f"- **Current usage**: `{cur_pct}` ({off.get('currentReset') or 'reset time unavailable'})")
        lines.append(f"- **Weekly limit**: `{wk_pct}` ({off.get('weeklyReset') or 'reset time unavailable'})")
        lines.append(f"- *Synced at*: `{off.get('fetchedAt', '')}`")
    else:
        note = off.get("note") or off.get("error") or "Not yet synced (click Refresh in Companion UI or ensure signed into Gemini Web)."
        lines.append(f"#### Official Gemini Web Usage Limits\n- {note}")

    if notice:
        lines.append(f"- **Active Rate-Limit Banner**: {notice.get('message')}")

    lines.append("#### Local Per-Profile Ledger")
    lines.append(
        f"- **Last 5 hours**: {r5['turns']} turns, {r5['tool_cards']} tool cards, ~{r5['est_tokens']:,} est tokens"
    )
    for model_name, stats in r5["by_model"].items():
        lines.append(f"  - `{model_name}`: {stats['turns']} turns, {stats['tool_cards']} tools, ~{stats['est_tokens']:,} tok")
    lines.append(
        f"- **Today**: {td['turns']} turns, {td['tool_cards']} tool cards, ~{td['est_tokens']:,} est tokens"
    )
    for model_name, stats in td["by_model"].items():
        lines.append(f"  - `{model_name}`: {stats['turns']} turns, {stats['tool_cards']} tools, ~{stats['est_tokens']:,} tok")
    return "\n".join(lines)


def _reconcile_final_text_tail(streamed_text: str, final_text: str) -> str:
    """Return only genuinely unstreamed trailing text from `final_text`.

    During live DOM streaming, Gemini Web often reflows earlier inline markdown
    (e.g. retroactively wrapping `"1. 标题"` into `"1. **标题**"`). The content
    script's `computeMarkdownDelta` intentionally skips already-emitted text when
    that happens, leaving `final_text` slightly longer than `streamed_text` while
    differing near the start. Naive prefix-index slicing would re-emit almost the
    entire response and duplicate the answer.
    """
    if not final_text or final_text == streamed_text:
        return ""
    if not streamed_text:
        return final_text
    if final_text.startswith(streamed_text):
        return final_text[len(streamed_text):]

    def _slice_final_by_plain_suffix(text: str, plain_suffix_len: int) -> str:
        if plain_suffix_len <= 0:
            return ""
        need = plain_suffix_len
        cut = len(text)
        while cut > 0 and need > 0:
            cut -= 1
            if text[cut] != "*":
                need -= 1
        return text[cut:]

    plain_streamed = streamed_text.replace("**", "")
    plain_final = final_text.replace("**", "")
    if not plain_final or plain_final == plain_streamed or plain_streamed.endswith(plain_final):
        return ""
    if plain_final.startswith(plain_streamed):
        return _slice_final_by_plain_suffix(final_text, len(plain_final) - len(plain_streamed))

    # Anchor near the end of already-streamed plain text to find only truly new suffix text.
    search_from = max(0, len(plain_streamed) - 96)
    for anchor_len in (24, 16, 8):
        if len(plain_streamed) < anchor_len:
            continue
        anchor = plain_streamed[-anchor_len:]
        tail_idx = plain_final.find(anchor, search_from)
        if tail_idx != -1:
            plain_after = plain_final[tail_idx + len(anchor):]
            if not plain_after:
                return ""
            return _slice_final_by_plain_suffix(final_text, len(plain_after))

    # Whitespace & inline emphasis normalization fallback (e.g. single-* or spacing reflow).
    norm_streamed = re.sub(r"\s+", " ", re.sub(r"[*_`]+", "", streamed_text)).strip()
    norm_final = re.sub(r"\s+", " ", re.sub(r"[*_`]+", "", final_text)).strip()
    if not norm_final or norm_final == norm_streamed or norm_streamed.endswith(norm_final):
        return ""
    if len(norm_streamed) >= 12 and norm_final.endswith(norm_streamed[-12:]):
        return ""

    # Last-resort prefix fallback ONLY when the divergence is strictly near the trailing edge
    # (never re-emit the whole body when a reflow occurred earlier in the message).
    if len(final_text) > len(streamed_text):
        p = 0
        max_p = min(len(streamed_text), len(final_text))
        while p < max_p and streamed_text[p] == final_text[p]:
            p += 1
        if p >= max(0, len(streamed_text) - 24):
            missing_tail = final_text[p:]
            if missing_tail and not streamed_text.endswith(missing_tail):
                return missing_tail
    return ""


async def query_conversation_progress(
    target: str = "",
    *,
    full: bool = False,
    exact: bool = False,
    include_turns: bool = False,
    open_if_closed: bool = True,
    session_key: str = "",
) -> Dict[str, Any]:
    """Inspect real-time Gemini Web conversation progress without acquiring turn_lock."""
    state.slot_pool.sync_primary_refs(state.turn_lock, state.session)
    norm_session = normalize_session_key(session_key)
    target_slot = state.slot_pool.find_by_session_key(norm_session) if norm_session else state.slot_pool.primary

    if target_slot is not None:
        slot_snap = target_slot.snapshot()
        bridge_busy = bool(target_slot.busy)
        bridge_turn = slot_snap.get("active_turn") or (
            state.active_turn_snapshot() if target_slot.is_primary else None
        )
        sess_snap = {
            "turn_count": int(getattr(target_slot.session, "turn_count", 0) or 0),
            "tool_card_count": int(getattr(target_slot.session, "tool_card_count", 0) or 0),
            "est_input_tokens": int(getattr(target_slot.session, "est_input_tokens", 0) or 0),
            "est_output_tokens": int(getattr(target_slot.session, "est_output_tokens", 0) or 0),
            "has_pending_handoff": bool(getattr(target_slot.session, "pending_handoff_brief", "")),
            "last_handoff_path": str(getattr(target_slot.session, "last_handoff_path", "") or ""),
            "busy": bridge_busy,
        }
    else:
        bridge_busy = False
        bridge_turn = None
        sess_snap = {
            "turn_count": 0,
            "tool_card_count": 0,
            "est_input_tokens": 0,
            "est_output_tokens": 0,
            "has_pending_handoff": False,
            "last_handoff_path": "",
            "busy": False,
        }
    last_turn = dict(state.last_turn_summary) if (not norm_session and state.last_turn_summary) else None
    ext = state.get_active_extension()

    def _finalize(payload: Dict[str, Any]) -> Dict[str, Any]:
        payload.setdefault("session_key", norm_session or "default")
        payload.setdefault("slot_id", target_slot.slot_id if target_slot is not None else "")
        payload["markdown"] = format_progress_markdown(payload)
        return payload

    if ext is None:
        return _finalize(
            {
                "ok": False,
                "connected": False,
                "phase": "disconnected",
                "bridge_busy": bridge_busy,
                "is_generating": False,
                "source": "none",
                "matched_conversation": None,
                "conversation": {
                    "id": "",
                    "title": "",
                    "url": "",
                    "active_model": "",
                    "thinking_level": "",
                    "chat_mode": "",
                },
                "dom": {},
                "content": {},
                "bridge_turn": bridge_turn,
                "last_turn_summary": last_turn,
                "session": sess_snap,
                "error": "Chrome extension is not connected to local bridge.",
            }
        )

    # For a named session with no explicit target: never leak slot_0's active tab.
    if norm_session and not target.strip():
        if target_slot is None:
            return _finalize(
                {
                    "ok": True,
                    "connected": True,
                    "phase": "idle",
                    "bridge_busy": False,
                    "is_generating": False,
                    "source": "unbound_session",
                    "tab_id": None,
                    "tab_active": False,
                    "matched_conversation": None,
                    "conversation": {
                        "id": "",
                        "title": "",
                        "url": "",
                        "active_model": ext.active_model or "",
                        "thinking_level": ext.thinking_level or "",
                        "chat_mode": ext.chat_mode or "",
                    },
                    "dom": {},
                    "content": {},
                    "bridge_turn": None,
                    "last_turn_summary": None,
                    "session": sess_snap,
                    "error": "",
                }
            )
        if not target_slot.is_primary and not target_slot.tab_id:
            return _finalize(
                {
                    "ok": True,
                    "connected": True,
                    "phase": str(bridge_turn.get("stage") or "sending") if (bridge_busy and bridge_turn) else "idle",
                    "bridge_busy": bridge_busy,
                    "is_generating": bool(bridge_busy),
                    "source": "slot_lazy",
                    "tab_id": None,
                    "tab_active": False,
                    "matched_conversation": None,
                    "conversation": {
                        "id": target_slot.conversation_id or "",
                        "title": target_slot.conversation_title or "",
                        "url": target_slot.url or "",
                        "active_model": ext.active_model or "",
                        "thinking_level": ext.thinking_level or "",
                        "chat_mode": ext.chat_mode or "",
                    },
                    "dom": {},
                    "content": {},
                    "bridge_turn": bridge_turn,
                    "last_turn_summary": None,
                    "session": sess_snap,
                    "error": "",
                }
            )

    inspect_req: Dict[str, Any] = {
        "type": "INSPECT_CONVERSATION_PROGRESS",
        "target": target.strip(),
        "full": bool(full or exact or include_turns),
        "exact": bool(exact),
        "includeTurns": bool(include_turns),
        "openIfClosed": bool(open_if_closed),
    }
    if not target.strip() and target_slot is not None and target_slot.tab_id:
        inspect_req["tabId"] = int(target_slot.tab_id)
        inspect_req["slotId"] = target_slot.slot_id

    try:
        resp = await state.send_ext_request(
            ext,
            inspect_req,
            timeout_s=30.0,
        )
    except Exception as exc:
        return _finalize(
            {
                "ok": False,
                "connected": True,
                "phase": "error",
                "bridge_busy": bridge_busy,
                "is_generating": False,
                "source": "error",
                "matched_conversation": None,
                "conversation": {
                    "id": "",
                    "title": "",
                    "url": ext.url or "",
                    "active_model": ext.active_model or "",
                    "thinking_level": ext.thinking_level or "",
                    "chat_mode": ext.chat_mode or "",
                },
                "dom": {},
                "content": {},
                "bridge_turn": bridge_turn,
                "last_turn_summary": last_turn,
                "session": sess_snap,
                "error": f"Failed to inspect Gemini Web progress: {exc}",
            }
        )

    prog = resp.get("progress") if isinstance(resp.get("progress"), dict) else {}
    matched = resp.get("matchedConversation") if isinstance(resp.get("matchedConversation"), dict) else None
    dom_ok = bool(resp.get("ok", True)) and bool(prog.get("ok", True))

    conv_id = str(prog.get("conversationId") or (matched or {}).get("id") or "")
    conv_url = str(prog.get("url") or (matched or {}).get("url") or (ext.url if not target else "") or "")
    conv_title = str(prog.get("title") or (matched or {}).get("title") or "")
    active_model = str(prog.get("activeModel") or ext.active_model or "")
    thinking_level = str(prog.get("thinkingLevel") or ext.thinking_level or "")
    chat_mode = str(prog.get("chatMode") or ext.chat_mode or "")

    phase = str(prog.get("phase") or resp.get("phase") or ("unknown" if dom_ok else "error"))
    is_generating = bool(prog.get("isGenerating"))
    # If the bridge itself is actively executing a turn on this conversation, reflect that
    # if DOM hasn't shown completion/stop-button transitions yet.
    if (
        bridge_busy
        and bridge_turn
        and (not conv_url or not bridge_turn.get("target_url") or conv_url == bridge_turn.get("target_url"))
        and phase in {"idle", "empty", "waiting_response", "loading"}
    ):
        phase = str(bridge_turn.get("stage") or "sending")
        is_generating = True

    turns_out: List[Dict[str, Any]] = []
    raw_turns = prog.get("turns")
    if isinstance(raw_turns, list):
        for idx, t in enumerate(raw_turns):
            if not isinstance(t, dict):
                continue
            reply_txt = str(t.get("assistantReply") or "")
            prompt_txt = str(t.get("userPrompt") or "")
            thought_txt = str(t.get("thought") or "")
            turns_out.append(
                {
                    "turn_index": int(t.get("turnIndex") or (idx + 1)),
                    "user_prompt": prompt_txt,
                    "thought_header": str(t.get("thoughtHeader") or ""),
                    "thought": thought_txt,
                    "assistant_reply": reply_txt,
                    "generated_files": list(t.get("generatedFiles") or []),
                    "has_images": int(t.get("hasImages") or 0),
                    "tool_cards": list(t.get("toolCards") or []),
                    "status": str(t.get("status") or ("completed" if reply_txt else "empty")),
                }
            )
    elif include_turns and (prog.get("lastUserPrompt") or prog.get("answerPreview")):
        turns_out.append(
            {
                "turn_index": max(1, int(prog.get("userTurnCount") or prog.get("responseCount") or 1)),
                "user_prompt": str(prog.get("lastUserPrompt") or ""),
                "thought_header": str(prog.get("thoughtHeader") or ""),
                "thought": str(prog.get("thoughtPreview") or ""),
                "assistant_reply": str(prog.get("answerPreview") or ""),
                "generated_files": list(prog.get("lastTurnGeneratedFiles") or []),
                "has_images": int(prog.get("hasImagesInLastTurn") or 0),
                "tool_cards": list(prog.get("toolCards") or []),
                "status": phase,
            }
        )

    # Keep slot / extension metadata strictly synced with live inspected Web DOM when idle.
    source_kind = str(resp.get("source") or "active_tab")
    if (
        dom_ok
        and not target.strip()
        and target_slot is not None
        and not target_slot.busy
        and source_kind in {"active_tab", "slot_tab"}
    ):
        live_user_turns = int(prog.get("userTurnCount") or 0)
        is_live_empty = (phase == "empty" and not conv_id and live_user_turns == 0)
        if target_slot.is_primary:
            _update_extension_conversation_meta(
                ext,
                url=conv_url or None,
                conversation_id=conv_id,
                conversation_title=conv_title or None,
                is_new_chat=is_live_empty,
                prefer_provided_title=bool(conv_title),
            )
            if "userTurnCount" in prog:
                state.session.turn_count = live_user_turns
        else:
            target_slot.conversation_id = conv_id
            if conv_url:
                target_slot.url = conv_url
            target_slot.conversation_title = "" if is_live_empty else conv_title
            if "userTurnCount" in prog:
                target_slot.session.turn_count = live_user_turns

    err_msg = str(resp.get("error") or prog.get("error") or "")
    return _finalize(
        {
            "ok": dom_ok and not err_msg,
            "connected": True,
            "phase": phase,
            "bridge_busy": bridge_busy,
            "is_generating": is_generating,
            "source": str(resp.get("source") or "active_tab"),
            "tab_id": resp.get("tabId"),
            "tab_active": bool(resp.get("tabActive", False)),
            "matched_conversation": matched,
            "conversation": {
                "id": conv_id,
                "title": conv_title,
                "url": conv_url,
                "active_model": active_model,
                "thinking_level": thinking_level,
                "chat_mode": chat_mode,
            },
            "dom": {
                "editor_ready": bool(prog.get("editorReady")),
                "user_turn_count": int(prog.get("userTurnCount") or 0),
                "response_count": int(prog.get("responseCount") or 0),
                "stop_visible": bool(prog.get("stopVisible")),
                "spinning": bool(prog.get("spinning")),
                "active_confirmation_cards": int(prog.get("activeConfirmationCards") or 0),
                "confirmation_cards": prog.get("confirmationCards") or [],
                "tool_cards_in_last_turn": int(prog.get("toolCardsInLastTurn") or 0),
                "tool_cards": prog.get("toolCards") or [],
                "generated_files": prog.get("generatedFiles") or [],
                "generated_files_in_last_turn": int(prog.get("generatedFilesInLastTurn") or 0),
                "has_images_in_last_turn": int(prog.get("hasImagesInLastTurn") or 0),
                "page_error": prog.get("pageError"),
                "local_active_turn": prog.get("localActiveTurn"),
                "inspected_at": prog.get("inspectedAt") or "",
            },
            "content": {
                "last_user_prompt": str(prog.get("lastUserPrompt") or ""),
                "thought_header": str(prog.get("thoughtHeader") or ""),
                "thought_chars": int(prog.get("thoughtChars") or 0),
                "thought_preview": str(prog.get("thoughtPreview") or ""),
                "answer_chars": int(prog.get("answerChars") or 0),
                "answer_preview": str(prog.get("answerPreview") or ""),
            },
            "turns": turns_out,
            "bridge_turn": bridge_turn,
            "last_turn_summary": last_turn,
            "session": sess_snap,
            "error": err_msg,
        }
    )


async def _save_extension_files(files_payload: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Accept pre-streamed HTTP binary uploads or decode legacy base64 payloads into MediaStore."""
    saved: List[Dict[str, Any]] = []
    for f in files_payload:
        if not isinstance(f, dict):
            continue
        if f.get("alreadySaved") and isinstance(f.get("mediaRecord"), dict):
            rec_fname = str(f["mediaRecord"].get("filename") or "")
            if rec_fname and state.media_store.resolve_safe_path(rec_fname):
                saved.append(f["mediaRecord"])
                continue
        b64 = f.get("dataBase64")
        if not b64 or not isinstance(b64, str):
            continue
        if len(b64) > int(MAX_ATTACH_BYTES * 1.4):
            continue
        try:
            raw_bytes = base64.b64decode(b64)
        except Exception:
            continue
        if len(raw_bytes) > MAX_ATTACH_BYTES:
            continue
        try:
            rec = state.media_store.save_downloaded_file(
                raw_bytes,
                filename=str(f.get("filename") or ""),
                mime_type=str(f.get("mimeType") or "application/octet-stream"),
                source="gemini_file",
                alt=str(f.get("filename") or "Generated File"),
            )
        except Exception:
            continue
        saved.append(rec)
        await state.broadcast_companion({"type": "MEDIA_ADDED", "item": rec})
    return saved


def _progress_matches_turn(
    prog: Dict[str, Any],
    *,
    turn_id: str,
    prompt_text: str,
    out_text_acc: str,
) -> bool:
    """Return True only when a post-reconnect progress snapshot clearly belongs to `turn_id`."""
    if not isinstance(prog, dict) or prog.get("phase") != "completed":
        return False
    if prog.get("isGenerating"):
        return False
    local_active = prog.get("localActiveTurn")
    if isinstance(local_active, dict) and local_active.get("turnId") == turn_id:
        return False
    ans_preview = str(prog.get("answerPreview") or "").strip()
    if not ans_preview:
        return False
    acc = (out_text_acc or "").strip()
    if acc:
        return ans_preview.startswith(acc[: min(len(acc), 80)])
    norm_prog_prompt = " ".join(str(prog.get("lastUserPrompt") or "").split())
    norm_submitted = " ".join((prompt_text or "").split())
    if not norm_prog_prompt or not norm_submitted:
        return False
    return norm_prog_prompt == norm_submitted or norm_submitted in norm_prog_prompt or norm_prog_prompt in norm_submitted


async def _ensure_slot_window(
    ext: ExtensionConnection,
    slot: SlotState,
    *,
    new_chat: bool = False,
) -> Tuple[bool, str]:
    """Provision (or reset) an independent Chrome window for a secondary pool slot."""
    if slot.is_primary:
        return True, ""
    saved_fg_hwnd = 0
    if not state.browser_windows_visible and not os.environ.get("PYTEST_CURRENT_TEST"):
        try:
            from bridge import wsl_proc

            if wsl_proc.is_wsl():
                saved_fg_hwnd = await asyncio.to_thread(wsl_proc.get_wsl_foreground_hwnd, 2.0)
        except Exception:
            saved_fg_hwnd = 0
    try:
        ensure_payload: Dict[str, Any] = {
            "type": "ENSURE_SLOT_WINDOW",
            "slotId": slot.slot_id,
            "newChat": bool(new_chat),
        }
        if not new_chat and slot.url and slot.url.startswith("https://gemini.google.com/"):
            ensure_payload["targetUrl"] = slot.url
        resp = await state.send_ext_request(
            ext,
            ensure_payload,
            timeout_s=45.0,
        )
    except Exception as exc:
        state.slot_pool.clear_window_binding(slot.slot_id)
        return False, (str(exc) or f"{exc.__class__.__name__} while opening {slot.slot_id}")
    except asyncio.CancelledError:
        # BaseException, so the branch above does not catch it. The half-created window must not
        # keep the *previous* session's tab_id, otherwise the next reuse leaks that conversation.
        state.slot_pool.forget_window_binding(slot.slot_id)
        raise

    if not isinstance(resp, dict) or not resp.get("ok") or not resp.get("tabId"):
        state.slot_pool.clear_window_binding(slot.slot_id)
        return False, str((resp or {}).get("error") or f"Failed to open window for {slot.slot_id}")

    slot.tab_id = int(resp["tabId"])
    slot.window_id = int(resp["windowId"]) if resp.get("windowId") is not None else slot.window_id
    slot.url = str(resp.get("url") or slot.url)

    # On WSL/Windows, Chrome clamps negative create coordinates onto the primary monitor;
    # immediately tuck the new pool window off-screen unless the user explicitly showed windows.
    if resp.get("created") and not state.browser_windows_visible and not os.environ.get("PYTEST_CURRENT_TEST"):
        try:
            from bridge import wsl_proc

            if wsl_proc.is_wsl():
                profiles_cfg = state.config.get("profiles") or {}
                active_profile = state.active_profile_id()
                configured_root = str(profiles_cfg.get("root_dir") or "").strip()
                win_profile_dir = wsl_proc.resolve_wsl_windows_profile_dir(
                    PROJECT_ROOT, active_profile, configured_root
                )
                if win_profile_dir:
                    await asyncio.to_thread(wsl_proc.control_wsl_browser_visibility, win_profile_dir, "hide")
                    if saved_fg_hwnd > 0:
                        await asyncio.to_thread(wsl_proc.restore_wsl_foreground_hwnd, saved_fg_hwnd, 2.0)
        except Exception as exc:
            logger.debug("Best-effort off-screen hide for %s skipped: %s", slot.slot_id, exc)
    return True, ""


def _extract_request_session_key(request: Request) -> str:
    raw = (
        request.headers.get("x-bridge-session")
        or request.headers.get("x-bridge-slot")
        or request.query_params.get("session")
        or ""
    )
    return normalize_session_key(raw)


def _extract_request_resume_target(request: Request) -> str:
    raw = (
        request.headers.get("x-bridge-resume")
        or request.query_params.get("resume")
        or ""
    )
    return str(raw).strip()[:256]


def _attach_slot_target(payload: Dict[str, Any], slot: Optional[SlotState]) -> Dict[str, Any]:
    """Attach explicit `tabId` / `slotId` when `slot` is an open secondary window slot."""
    if slot is not None and not slot.is_primary and slot.tab_id:
        payload["tabId"] = slot.tab_id
        payload["slotId"] = slot.slot_id
    return payload


def _extract_request_timeout_s(request: Request) -> Optional[float]:
    """Parse optional per-request timeout in seconds from X-Bridge-Timeout header or ?timeout=."""
    raw = (
        request.headers.get("x-bridge-timeout")
        or request.query_params.get("timeout")
        or ""
    ).strip()
    if not raw:
        return None
    try:
        val = float(raw)
    except ValueError:
        return None
    if val <= 0 or not (val == val):  # reject <=0 and NaN
        return None
    return max(5.0, min(7200.0, val))


async def execute_web_turn(
    ext: ExtensionConnection,
    prompt_text: str,
    images: List[Dict[str, Any]],
    *,
    apply_prefix: bool,
    new_chat: bool = False,
    model_alias: str = "gemini-web",
    count_in_session: bool = True,
    slot: Optional[SlotState] = None,
    turn_timeout_s: Optional[float] = None,
) -> AsyncGenerator[Dict[str, Any], None]:
    """Send a prompt to Gemini Web via extension WS and yield typed events."""
    active_slot = slot or state.slot_pool.primary
    slot_session = active_slot.session
    turn_id = "turn_" + uuid.uuid4().hex[:12]
    q: asyncio.Queue[Dict[str, Any]] = asyncio.Queue()
    state.active_turn_queues[turn_id] = q

    mcp = state.resolve_prefix_settings()
    stream_cfg = state.config.get("stream") or {}
    media_cfg = state.config.get("media") or {}
    # 3600s default: long review/repo-wide turns legitimately exceed 10 minutes.
    # Callers (e.g. headless subagents via --timeout / X-Bridge-Timeout) may supply
    # a per-request turn_timeout_s tailored to the specific task type.
    if turn_timeout_s is not None and turn_timeout_s > 0:
        timeout_s = max(5.0, min(7200.0, float(turn_timeout_s)))
    else:
        timeout_s = float(stream_cfg.get("turn_timeout_s") or 3600)

    payload: Dict[str, Any] = {
        "type": "SEND_PROMPT",
        "turnId": turn_id,
        "text": prompt_text,
        "images": images,
        "newChat": new_chat,
        "settleMs": max(800, int(stream_cfg.get("settle_ms") or 1000)),
        "turnTimeoutS": max(5, int(round(timeout_s))),
        "minCapturePx": int(media_cfg.get("min_capture_px") or 128),
        "autoDownloadFiles": bool(media_cfg.get("auto_download_files", True)),
        "preferredMode": "task",
        "prefixConfig": {
            "apply": apply_prefix,
            "extra_prefix": mcp.get("text", ""),
            "extra_prefix_scope": mcp.get("scope", "first_turn"),
        },
    }
    if not active_slot.is_primary and active_slot.tab_id:
        payload["tabId"] = active_slot.tab_id
        payload["slotId"] = active_slot.slot_id

    in_tokens = estimate_tokens(prompt_text) + len(images) * 258
    out_text_acc = ""
    thought_text_acc = ""
    turn_tool_cards = 0
    turn_terminal_recorded = False
    started_at = time.time()
    emitted_tool_notice = False
    emitted_approval_notice = False
    saved_media_recs: List[Dict[str, Any]] = []
    saved_file_recs: List[Dict[str, Any]] = []

    turn_tracker: Dict[str, Any] = {
        "turn_id": turn_id,
        "slot_id": active_slot.slot_id,
        "session_key": active_slot.session_key or ("default" if active_slot.is_primary else ""),
        "started_at": started_at,
        "stage": "sending",
        "stage_detail": "",
        "prompt_preview": (prompt_text or "").strip()[:240],
        "new_chat": bool(new_chat),
        "thought_chars": 0,
        "thought_tail": "",
        "text_chars": 0,
        "text_tail": "",
        "tool_cards": 0,
        "saved_images": 0,
        "saved_files": 0,
        "target_url": str(active_slot.url or ext.url or ""),
    }
    active_slot.active_turn = turn_tracker
    if active_slot.is_primary:
        state.active_turn = turn_tracker

    def _record_terminal(status: str, *, text_len: int = 0, tool_cards: int = 0, error: str = "") -> None:
        nonlocal turn_terminal_recorded
        turn_terminal_recorded = True
        finished_at = time.time()
        state.last_turn_summary = {
            "turn_id": turn_id,
            "status": status,
            "started_at": started_at,
            "finished_at": finished_at,
            "elapsed_s": round(max(0.0, finished_at - started_at), 1),
            "prompt_preview": turn_tracker["prompt_preview"],
            "thought_chars": len(thought_text_acc),
            "text_chars": text_len or len(out_text_acc),
            "tool_cards": tool_cards,
            "saved_images": len(saved_media_recs),
            "saved_files": len(saved_file_recs),
            "error": error,
        }

    try:
        await ext.ws.send_text(json.dumps(payload, ensure_ascii=False))
        grace_s = 5.0 if (turn_timeout_s is not None and turn_timeout_s > 0) else 15.0
        deadline = time.monotonic() + timeout_s + grace_s
        ws_reconnect_grace_s = max(0.0, float(stream_cfg.get("ws_reconnect_grace_s", 30.0)))
        expected_profile = ext.profile_id
        disconnected_since: Optional[float] = None
        rebound_probe_at: float = 0.0

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                slot_session.last_failed_prompt = prompt_text
                err_txt = f"Bridge timed out after {int(round(timeout_s))}s."
                cancel_msg: Dict[str, Any] = {"type": "CANCEL_TURN", "turnId": turn_id}
                if not active_slot.is_primary and active_slot.tab_id:
                    cancel_msg["tabId"] = active_slot.tab_id
                    cancel_msg["slotId"] = active_slot.slot_id
                with suppress(Exception):
                    await ext.ws.send_text(json.dumps(cancel_msg, ensure_ascii=False))
                _record_terminal("timeout", error=err_txt)
                yield {"kind": "error", "code": "timeout", "error": err_txt}
                return

            poll_slice = 2.0 if (disconnected_since is not None or rebound_probe_at > 0.0) else 15.0
            try:
                ev = await asyncio.wait_for(q.get(), timeout=min(remaining, poll_slice))
                disconnected_since = None
                rebound_probe_at = 0.0
            except asyncio.TimeoutError:
                if ext.client_id not in state.extensions:
                    matching = [
                        cand_ext
                        for cand_ext in state.extensions.values()
                        if cand_ext.profile_id == expected_profile
                    ]
                    rebound = (
                        sorted(
                            matching,
                            key=lambda c: (c.editor_ready, bool(c.url), c.last_seen),
                            reverse=True,
                        )[0]
                        if matching
                        else None
                    )
                    if rebound is not None:
                        logger.info(
                            "Rebound active turn %s from %s to reconnected extension %s",
                            turn_id,
                            ext.client_id,
                            rebound.client_id,
                        )
                        ext = rebound
                        disconnected_since = None
                        rebound_probe_at = time.monotonic() + 8.0
                        continue
                    now_m = time.monotonic()
                    if disconnected_since is None:
                        disconnected_since = now_m
                        logger.warning(
                            "Extension WS disconnected mid-turn (%s); waiting up to %.0fs for reconnect...",
                            turn_id,
                            ws_reconnect_grace_s,
                        )
                    if now_m - disconnected_since >= ws_reconnect_grace_s:
                        slot_session.last_failed_prompt = prompt_text
                        err_txt = "Extension WebSocket disconnected mid-turn."
                        _record_terminal("disconnected", error=err_txt)
                        yield {"kind": "error", "code": "ws_disconnected", "error": err_txt}
                        return
                    continue
                if rebound_probe_at and time.monotonic() >= rebound_probe_at:
                    rebound_probe_at = 0.0
                    try:
                        probe_req: Dict[str, Any] = {
                            "type": "INSPECT_CONVERSATION_PROGRESS",
                            "target": "",
                            "full": True,
                            "exact": True,
                        }
                        if active_slot.tab_id:
                            probe_req["tabId"] = int(active_slot.tab_id)
                            probe_req["slotId"] = active_slot.slot_id
                        prog_resp = await state.send_ext_request(
                            ext,
                            probe_req,
                            timeout_s=10.0,
                        )
                        prog = (prog_resp.get("progress") if isinstance(prog_resp, dict) else None) or {}
                        if _progress_matches_turn(
                            prog,
                            turn_id=turn_id,
                            prompt_text=prompt_text,
                            out_text_acc=out_text_acc,
                        ):
                            logger.info("Recovered completed turn %s via progress probe after WS reconnect", turn_id)
                            await q.put(
                                {
                                    "type": "TURN_DONE",
                                    "turnId": turn_id,
                                    "finalText": str(prog.get("answerPreview") or ""),
                                    "url": prog.get("url"),
                                    "conversationId": prog.get("conversationId"),
                                    "conversationTitle": prog.get("title"),
                                    "activeModel": prog.get("activeModel"),
                                    "toolCards": int(prog.get("toolCardsInLastTurn") or 0),
                                }
                            )
                        elif not prog.get("error"):
                            # Still generating after reconnect; continue probing periodically
                            rebound_probe_at = time.monotonic() + 8.0
                    except Exception as probe_exc:
                        logger.debug("Post-reconnect progress probe skipped for %s: %s", turn_id, probe_exc)
                continue

            ev_type = ev.get("type")
            if ev_type == "TURN_STAGE":
                stage = str(ev.get("stage") or "")
                turn_tracker["stage"] = stage or turn_tracker["stage"]
                turn_tracker["stage_detail"] = str(ev.get("detail") or "")
                if stage == "tool_call":
                    emitted_approval_notice = False
                    if not emitted_tool_notice:
                        emitted_tool_notice = True
                        yield {"kind": "delta", "text": "\n> [Gemini Web: invoking MCP tool...]\n\n"}
                elif stage == "waiting_approval":
                    if not emitted_approval_notice:
                        emitted_approval_notice = True
                        yield {
                            "kind": "delta",
                            "text": "\n> [Gemini Web: waiting for tool confirmation in browser (click Allow to continue)...]\n\n",
                        }
                elif stage in {"thinking", "generating"}:
                    emitted_approval_notice = False
                elif stage == "chip_fallback":
                    logger.warning("Turn %s chip fallback: %s", turn_id, ev.get("detail"))
            elif ev_type == "THOUGHT_DELTA":
                t_delta = ev.get("delta") or ""
                if t_delta:
                    thought_text_acc += t_delta
                    turn_tracker["thought_chars"] = len(thought_text_acc)
                    turn_tracker["thought_tail"] = thought_text_acc[-600:]
                    if turn_tracker["stage"] == "sending":
                        turn_tracker["stage"] = "thinking"
                    yield {"kind": "thought", "text": t_delta}
            elif ev_type == "STREAM_DELTA":
                delta = ev.get("delta") or ""
                if delta:
                    out_text_acc += delta
                    turn_tracker["text_chars"] = len(out_text_acc)
                    turn_tracker["text_tail"] = out_text_acc[-1200:]
                    turn_tracker["stage"] = "generating"
                    yield {"kind": "delta", "text": delta}
            elif ev_type == "OUTPUT_IMAGES":
                imgs = ev.get("images") or []
                auto_open = bool(media_cfg.get("auto_open_image", False))
                for img in imgs:
                    if not isinstance(img, dict):
                        continue
                    b64 = img.get("dataBase64")
                    if not b64 or not isinstance(b64, str):
                        continue
                    try:
                        rec = state.media_store.save_base64_image(
                            b64,
                            mime_type=img.get("mimeType") or "image/png",
                            source="gemini",
                            alt=img.get("alt") or "Generated Image",
                        )
                    except Exception as exc:
                        logger.warning("Failed to save OUTPUT_IMAGES item: %s", exc)
                        continue
                    saved_media_recs.append(rec)
                    if auto_open:
                        safe_open = state.media_store.resolve_openable_path(str(rec.get("filename") or ""))
                        if safe_open is not None:
                            await asyncio.to_thread(open_local_path, safe_open)
                    await state.broadcast_companion({"type": "MEDIA_ADDED", "item": rec})
                turn_tracker["saved_images"] = len(saved_media_recs)
            elif ev_type == "OUTPUT_FILES":
                saved_file_recs.extend(await _save_extension_files(ev.get("files") or []))
                turn_tracker["saved_files"] = len(saved_file_recs)
            elif ev_type == "TURN_ERROR":
                code = ev.get("code") or "turn_error"
                err_msg = ev.get("error") or "Unknown Gemini Web error"
                slot_session.last_failed_prompt = prompt_text
                slot_session.last_error = f"[{code}] {err_msg}"
                _record_terminal("error", error=f"[{code}] {err_msg}")
                yield {"kind": "error", "code": code, "error": err_msg}
                return
            elif ev_type == "TURN_DONE":
                final_text = ev.get("finalText") or out_text_acc
                tool_cards = int(ev.get("toolCards") or 0)
                turn_tool_cards = tool_cards
                if ev.get("activeModel"):
                    ext.active_model = str(ev["activeModel"])
                if ev.get("url"):
                    active_slot.url = str(ev["url"])
                if ev.get("conversationId"):
                    active_slot.conversation_id = str(ev["conversationId"])
                if ev.get("conversationTitle"):
                    active_slot.conversation_title = str(ev["conversationTitle"])
                if not active_slot.is_primary and active_slot.session_key and (
                    active_slot.conversation_id or active_slot.url
                ):
                    state.slot_pool.remember_session(
                        active_slot.session_key,
                        conversation_id=active_slot.conversation_id,
                        url=active_slot.url,
                        title=active_slot.conversation_title,
                        turn_count=int(getattr(active_slot.session, "turn_count", 0) or 0),
                    )
                if active_slot.is_primary and (
                    ev.get("url") is not None
                    or ev.get("conversationId") is not None
                    or ev.get("conversationTitle") is not None
                    or "isNewChat" in ev
                ):
                    _update_extension_conversation_meta(
                        ext,
                        url=str(ev["url"]) if ev.get("url") is not None else None,
                        conversation_id=str(ev["conversationId"]) if ev.get("conversationId") is not None else None,
                        conversation_title=str(ev["conversationTitle"]) if ev.get("conversationTitle") is not None else None,
                        is_new_chat=ev.get("isNewChat") if "isNewChat" in ev else None,
                    )

                # Emit only genuinely unstreamed trailing text present in final_text
                if final_text:
                    missing_tail = _reconcile_final_text_tail(out_text_acc, final_text)
                    out_text_acc = final_text
                    if missing_tail:
                        yield {"kind": "delta", "text": missing_tail}

                # Append saved generated image & file links
                if saved_media_recs:
                    img_lines = ["\n"]
                    for idx, rec in enumerate(saved_media_recs, start=1):
                        img_lines.append(f"[Generated Image {idx}]({rec['file_url']})")
                    yield {"kind": "delta", "text": "\n".join(img_lines) + "\n"}
                if saved_file_recs:
                    file_lines = [""]
                    for rec in saved_file_recs:
                        sz = _format_bytes(int(rec.get("size_bytes") or 0))
                        file_lines.append(
                            f"[Generated File: {rec['filename']} ({sz})]({rec['file_url']}) (`{rec['path']}`)"
                        )
                    file_lines.append("")
                    file_lines.append("本地路径（可用 /download 复制到任意目录）：")
                    for rec in saved_file_recs:
                        file_lines.append(f"- {rec['path']}")
                    yield {"kind": "delta", "text": "\n".join(file_lines) + "\n"}

                out_tokens = estimate_tokens(final_text)
                if count_in_session:
                    slot_session.turn_count += 1
                    slot_session.tool_card_count += tool_cards
                    slot_session.est_input_tokens += in_tokens
                    slot_session.est_output_tokens += out_tokens
                    slot_session.last_error = ""
                    state.record_usage_event(
                        profile_id=ext.profile_id or state.active_profile_id(),
                        model_label=ext.active_model or model_alias,
                        tool_cards=tool_cards,
                        est_in=in_tokens,
                        est_out=out_tokens,
                    )

                _record_terminal("done", text_len=len(final_text or out_text_acc), tool_cards=tool_cards)
                await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})
                yield {
                    "kind": "done",
                    "final_text": final_text,
                    "tool_cards": tool_cards,
                    "in_tokens": in_tokens,
                    "out_tokens": out_tokens,
                }
                return
    finally:
        state.active_turn_queues.pop(turn_id, None)
        if not turn_terminal_recorded:
            _record_terminal(
                "cancelled",
                tool_cards=turn_tool_cards,
                error="Turn interrupted or caller disconnected before completion.",
            )
            # Best-effort notify the extension to stop generating in this slot's tab
            # when the caller disconnects or times out before the server deadline.
            if ext.client_id in state.extensions:
                cancel_msg: Dict[str, Any] = {"type": "CANCEL_TURN", "turnId": turn_id}
                if not active_slot.is_primary and active_slot.tab_id:
                    cancel_msg["tabId"] = active_slot.tab_id
                    cancel_msg["slotId"] = active_slot.slot_id
                async def _send_bg_cancel(ws_obj: Any = ext.ws, msg: Dict[str, Any] = cancel_msg) -> None:
                    with suppress(Exception):
                        await ws_obj.send_text(json.dumps(msg, ensure_ascii=False))
                with suppress(RuntimeError):
                    asyncio.get_running_loop().create_task(_send_bg_cancel())
        if active_slot.active_turn and active_slot.active_turn.get("turn_id") == turn_id:
            active_slot.active_turn = None
        active_slot.last_used_at = time.time()
        if state.active_turn and state.active_turn.get("turn_id") == turn_id:
            state.active_turn = None


async def perform_handoff(
    ext: ExtensionConnection,
    slot: Optional[SlotState] = None,
) -> Tuple[bool, str, str]:
    """Summarize current Gemini Web session, save handoff markdown, open fresh chat, reset counters.

    Everything is routed through the *target slot*: a secondary slot must summarize, roll over
    and seed its own tab/session, otherwise a `/handoff` issued from `slot_1` would silently
    rewrite `slot_0`'s conversation while the caller reads the (still empty) brief of its own
    slot session. The caller is expected to already hold ``slot.lock``.
    """
    state.slot_pool.sync_primary_refs(state.turn_lock, state.session)
    target_slot = slot or state.slot_pool.primary
    slot_session = target_slot.session
    ho = state.config.get("handoff") or {}
    handoff_prompt = str(
        ho.get("prompt")
        or "Summarize our current session into a compact handoff brief (<1200 words) for a fresh chat. Do not call any tools."
    )

    summary_parts: List[str] = []
    final_summary = ""
    async for ev in execute_web_turn(
        ext,
        handoff_prompt,
        [],
        apply_prefix=False,
        new_chat=False,
        count_in_session=False,
        slot=target_slot,
    ):
        if ev["kind"] == "delta":
            summary_parts.append(ev["text"])
        elif ev["kind"] == "error":
            return False, f"Handoff summary failed: {ev['error']}", ""
        elif ev["kind"] == "done":
            final_summary = ev.get("final_text") or "".join(summary_parts)

    final_summary = final_summary.strip()
    if not final_summary:
        return False, "Handoff summary returned empty text.", ""

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    handoff_file = HANDOFFS_DIR / f"{stamp}.md"
    handoff_doc = (
        f"# Gemini Web Session Handoff ({stamp})\n\n"
        f"- Profile: `{state.active_profile_id()}`\n"
        f"- Slot: `{target_slot.slot_id}`\n"
        f"- Previous turns: {slot_session.turn_count}\n"
        f"- Previous est tokens: ~{slot_session.total_est_tokens():,}\n\n"
        f"---\n\n"
        f"{final_summary}\n"
    )
    handoff_file.write_text(handoff_doc, encoding="utf-8")

    # Open a fresh chat to clear DOM bloat & reset context counters
    handoff_url = ""
    try:
        new_payload: Dict[str, Any] = {"type": "NEW_CHAT"}
        if not target_slot.is_primary and target_slot.tab_id:
            new_payload["tabId"] = target_slot.tab_id
            new_payload["slotId"] = target_slot.slot_id
        new_resp = await state.send_ext_request(ext, new_payload, timeout_s=20.0)
        if isinstance(new_resp, dict) and new_resp.get("url"):
            handoff_url = str(new_resp["url"])
    except Exception as exc:
        logger.warning("NEW_CHAT after handoff returned warning: %s", exc)

    if target_slot.is_primary:
        _reset_extension_to_new_chat(ext, handoff_url)
    else:
        target_slot.url = handoff_url or target_slot.url
        target_slot.conversation_id = ""
        target_slot.conversation_title = "New Chat"
    slot_session.reset()
    slot_session.pending_handoff_brief = final_summary
    slot_session.last_handoff_path = str(handoff_file.resolve())
    await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})
    return True, final_summary, str(handoff_file.resolve())


async def apply_default_mode_to_new_chat(ext: ExtensionConnection) -> str:
    """Re-apply the configured default Chat/Task mode right after a fresh /app chat.

    Gemini re-renders the Chat/Task pill toggle asynchronously on a new conversation
    and tends to fall back to Chat. The preferredMode carried on SEND_PROMPT only
    fixes this when the user sends the first message, so callers creating a new chat
    (/new, handoff, companion New Chat) invoke this to make the chosen default
    effective immediately, before the first turn.
    Returns the applied mode label (e.g. "Task") or "" when nothing was changed.
    """
    desired = "task"
    # NOTE: don't gate on ext.url here. Right after NEW_CHAT the cached url may
    # still point at the old /app/<id>; switchChatMode() on the extension side
    # already navigates to /app and waits for the pill toggle to render.
    try:
        resp = await state.send_ext_request(
            ext, {"type": "SWITCH_CHAT_MODE", "target": desired}, timeout_s=12.0
        )
        if resp and resp.get("ok"):
            ext.chat_mode = str(resp.get("chatMode") or desired.title())
            await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})
            return ext.chat_mode
    except Exception as exc:
        logger.warning("Failed to apply default mode %s after new chat: %s", desired, exc)
    return ""


async def _resume_conversation_on_slot(
    ext: ExtensionConnection,
    slot: SlotState,
    target_chat: str,
) -> Tuple[bool, Dict[str, Any], str]:
    """Open and bind a historical Gemini conversation on the given slot (primary or secondary)."""
    target = str(target_chat or "").strip()
    if not target:
        return True, {}, ""
    explicit_cid = _extract_conv_id(target)
    if not explicit_cid and re.fullmatch(r"(?:c_)?[0-9a-f]{12,32}", target, re.IGNORECASE):
        explicit_cid = target[2:] if target.lower().startswith("c_") else target
    live_cid = (ext.conversation_id if slot.is_primary else slot.conversation_id) or ""
    live_is_new = bool(ext.is_new_chat) if slot.is_primary else (not live_cid)
    if explicit_cid and live_cid and not live_is_new and live_cid.lower() == explicit_cid.lower():
        return True, {"ok": True, "already_open": True, "item": {"id": live_cid}}, ""

    payload = _attach_slot_target({"type": "OPEN_CONVERSATION", "target": target}, slot)
    try:
        resp = await state.send_ext_request(ext, payload, timeout_s=35.0)
    except Exception as exc:
        return False, {}, str(exc) or f"{exc.__class__.__name__}"

    if not isinstance(resp, dict) or not resp.get("ok"):
        err = str((resp or {}).get("error") or f"No matching conversation found for {target!r}")
        return False, resp if isinstance(resp, dict) else {}, err

    item = resp.get("item") or {}
    item_url = str(item.get("url") or "").strip()
    item_id = str(item.get("id") or _extract_conv_id(item_url) or explicit_cid or "").strip()
    item_title = str(item.get("title") or target).strip()
    user_turn_count = int(resp.get("userTurnCount") or 0)

    slot.session.reset()
    if user_turn_count > 0:
        slot.session.turn_count = user_turn_count
    if slot.is_primary:
        _update_extension_conversation_meta(
            ext,
            url=item_url or None,
            conversation_id=item_id if item_id else None,
            conversation_title=item_title,
            is_new_chat=False,
            prefer_provided_title=True,
        )
    else:
        if item_url:
            slot.url = item_url
        if item_id:
            slot.conversation_id = item_id
        if item_title:
            slot.conversation_title = item_title
        if slot.session_key and (slot.conversation_id or slot.url):
            state.slot_pool.remember_session(
                slot.session_key,
                conversation_id=slot.conversation_id,
                url=slot.url,
                title=slot.conversation_title,
                turn_count=int(getattr(slot.session, "turn_count", 0) or 0),
            )
    await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})
    return True, resp, ""


async def stream_turn_chunks(
    body: Dict[str, Any],
    model_alias: str,
    *,
    session_key: Optional[str] = None,
    resume_target: str = "",
    turn_timeout_s: Optional[float] = None,
    full_history_brief: bool = True,
) -> AsyncGenerator[Dict[str, Any], None]:
    """Core turn processor yielding Gemini GenerateContentResponse chunks.

    ``full_history_brief=False`` keeps the /history switch reply to a single status line.
    The TUI task view replays the conversation from live Web state right after that reply,
    so a last-prompt/last-reply summary would print the same turn twice.
    """
    state.slot_pool.sync_primary_refs(state.turn_lock, state.session)
    parsed = extract_latest_user_turn(body)
    if parsed.dropped_bytes:
        logger.info("Dropped %d bytes of agy tools/systemInstruction for model=%s", parsed.dropped_bytes, model_alias)
    # agy interactive TUI fires a parallel background request on gemini-*-flash-lite-* (e.g.
    # gemini-3.1-flash-lite-preview) for title/summary generation ~500ms before the real user turn.
    # Always short-circuit it locally so it never steals turn_lock or hits Gemini Web!
    if parsed.is_agy_aux_request or "flash-lite" in model_alias.lower():
        logger.info("Short-circuited agy internal auxiliary request (model=%s, len=%d)", model_alias, len(parsed.text))
        clean_aux = (parsed.text or "").strip()
        title_snippet = clean_aux.splitlines()[0][:40] if clean_aux else "Gemini Web Session"
        yield build_gemini_chunk(
            title_snippet or "Gemini Web Session",
            finish_reason="STOP",
            usage_metadata={"promptTokenCount": 8, "candidatesTokenCount": 4, "totalTokenCount": 12},
            model_version=model_alias,
        )
        return
    logger.info("Extracted latest user text (len=%d)", len(parsed.text))

    if parsed.image_errors:
        err_md = "**Attachment error:**\n" + "\n".join(f"- {e}" for e in parsed.image_errors)
        yield build_gemini_chunk(err_md, finish_reason="STOP", model_version=model_alias)
        return

    directive = parse_slash_directive(parsed.text)

    # 1) /status — instant local report, does not touch Gemini Web
    if directive.command == "status":
        md = format_status_markdown()
        yield build_gemini_chunk(
            md,
            finish_reason="STOP",
            usage_metadata={"promptTokenCount": estimate_tokens(parsed.text), "candidatesTokenCount": estimate_tokens(md), "totalTokenCount": estimate_tokens(parsed.text) + estimate_tokens(md)},
            model_version=model_alias,
        )
        return

    # 1.5) /progress (aliases /live, /peek) — real-time Gemini Web conversation status without blocking turn_lock
    if directive.command == "progress":
        target_chat, full_flag = _parse_progress_args(directive.arg)
        report = await query_conversation_progress(
            target=target_chat,
            full=full_flag,
            session_key=session_key or "",
        )
        md = str(report.get("markdown") or format_progress_markdown(report))
        yield build_gemini_chunk(
            md,
            finish_reason="STOP",
            usage_metadata={"promptTokenCount": estimate_tokens(parsed.text), "candidatesTokenCount": estimate_tokens(md), "totalTokenCount": estimate_tokens(parsed.text) + estimate_tokens(md)},
            model_version=model_alias,
        )
        return

    ext = state.get_active_extension()

    # 2) /usage — pull official Gemini Web Usage limits if connected + local ledger
    if directive.command == "usage":
        official_override = None
        if ext is not None:
            try:
                resp = await state.send_ext_request(ext, {"type": "FETCH_OFFICIAL_USAGE"}, timeout_s=35.0)
                if resp and resp.get("type") == "OFFICIAL_USAGE":
                    official_override = resp
                    state.official_usage[state.active_profile_id()] = resp
                    await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})
            except Exception as exc:
                logger.warning("FETCH_OFFICIAL_USAGE failed: %s", exc)
        md = format_usage_markdown(official_override)
        yield build_gemini_chunk(md, finish_reason="STOP", model_version=model_alias)
        return

    if ext is None:
        msg = (
            "**Gemini Web Bridge is not connected to Chrome extension.**\n\n"
            "1. Launch the Gemini Engine window via `启动Gemini引擎.cmd`.\n"
            "2. Ensure the `Always Allow + Gemini Bridge` extension is loaded and a `https://gemini.google.com/app` tab is open.\n"
            "3. Run `/status` to verify connection."
        )
        yield build_gemini_chunk(msg, finish_reason="STOP", model_version=model_alias)
        return

    # 3) /model or /model <name>
    if directive.command == "model":
        if not directive.arg:
            try:
                resp = await state.send_ext_request(ext, {"type": "LIST_MODELS"}, timeout_s=15.0)
                active_m = resp.get("activeModel") or ext.active_model or "Unknown"
                models = resp.get("models") or ext.available_models or []
                err = resp.get("error") or ""
                lines = [f"**Active Gemini Web Model**: `{active_m}`"]
                if models:
                    lines.append("\n**Available Models:**")
                    active_tok = active_m.strip().lower()
                    for m in models:
                        ml = m.lower()
                        is_active = bool(
                            active_tok
                            and (
                                ml == active_tok
                                or re.search(rf"(?<![a-z0-9]){re.escape(active_tok)}(?![a-z0-9])", ml)
                            )
                        )
                        marker = " *(active)*" if is_active else ""
                        lines.append(f"- `{m}`{marker}")
                if err:
                    lines.append(f"\n> Note: {err}")
                example_hint = "`/model Neon` or `/model Hydrogen`" if any("neon" in m.lower() or "hydrogen" in m.lower() for m in models) else "`/model Pro` or `/model Thinking`"
                lines.append(f"\nUse `/model <name>` (fuzzy match, e.g. {example_hint}) to switch.")
                yield build_gemini_chunk("\n".join(lines), finish_reason="STOP", model_version=model_alias)
            except Exception as exc:
                yield build_gemini_chunk(f"Failed to query models: `{exc}`", finish_reason="STOP", model_version=model_alias)
            return
        else:
            try:
                resp = await state.send_ext_request(
                    ext,
                    {"type": "SWITCH_MODEL", "target": directive.arg},
                    timeout_s=15.0,
                )
                if resp.get("switched"):
                    ext.active_model = resp.get("activeModel") or directive.arg
                    await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})
                    yield build_gemini_chunk(
                        f"Switched Gemini Web model to **`{ext.active_model}`**.",
                        finish_reason="STOP",
                        model_version=model_alias,
                    )
                else:
                    yield build_gemini_chunk(
                        f"Could not switch model to `{directive.arg}`: {resp.get('error') or 'no matching option'}",
                        finish_reason="STOP",
                        model_version=model_alias,
                    )
            except Exception as exc:
                yield build_gemini_chunk(f"Model switch failed: `{exc}`", finish_reason="STOP", model_version=model_alias)
            return

    # 3.4) /think or /think <level> (Low / Medium / High / Max / Auto)
    if directive.command == "think":
        target_lvl = directive.arg.strip()
        try:
            resp = await state.send_ext_request(
                ext,
                {"type": "SWITCH_THINKING", "target": target_lvl},
                timeout_s=15.0,
            )
            if resp.get("thinkingLevel"):
                ext.thinking_level = str(resp["thinkingLevel"])
            if resp.get("activeModel"):
                ext.active_model = str(resp["activeModel"])
            if isinstance(resp.get("levels"), list):
                ext.available_thinking_levels = [str(x) for x in resp["levels"]]
            await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})

            if not target_lvl:
                lines = [
                    f"**Active Thinking Level**: `{ext.thinking_level or 'Default'}` (Model: `{ext.active_model or 'Unknown'}`)"
                ]
                lvls = ext.available_thinking_levels
                if lvls:
                    lines.append("\n**Available Thinking Levels:**")
                    for lv in lvls:
                        mark = " *(active)*" if lv.lower() == (ext.thinking_level or "").lower() else ""
                        lines.append(f"- `{lv}`{mark}")
                    lines.append("\nUse `/think low`, `/think medium`, or `/think high` (or `!think ...` in TUI) to switch.")
                elif resp.get("error"):
                    lines.append(f"\n> Note: {resp['error']}")
                else:
                    lines.append("\nUse `/think low`, `/think medium`, or `/think high` (or `!think ...` in TUI) to switch.")
                yield build_gemini_chunk("\n".join(lines), finish_reason="STOP", model_version=model_alias)
            elif resp.get("switched"):
                yield build_gemini_chunk(
                    f"Switched Thinking Level to **`{ext.thinking_level}`** (Model: `{ext.active_model}`).",
                    finish_reason="STOP",
                    model_version=model_alias,
                )
            else:
                yield build_gemini_chunk(
                    f"Could not switch Thinking Level to `{target_lvl}`: {resp.get('error') or 'no matching option'}",
                    finish_reason="STOP",
                    model_version=model_alias,
                )
        except Exception as exc:
            yield build_gemini_chunk(f"Thinking level command failed: `{exc}`", finish_reason="STOP", model_version=model_alias)
        return

    # 3.5) /mode — permanently locked to Task mode
    if directive.command == "mode":
        target_mode = directive.arg.strip().lower()
        if not target_mode:
            yield build_gemini_chunk(
                f"**Active Gemini Web Mode**: `{ext.chat_mode or 'Task'}`（已永久锁定 **Task** 模式，已禁用 Chat 模式）。",
                finish_reason="STOP",
                model_version=model_alias,
            )
            return
        if target_mode != "task":
            yield build_gemini_chunk(
                "已永久锁定 **Task** 模式，不支持切换到 Chat 或其他模式。",
                finish_reason="STOP",
                model_version=model_alias,
            )
            return
        try:
            resp = await state.send_ext_request(ext, {"type": "SWITCH_CHAT_MODE", "target": "task"}, timeout_s=12.0)
            if resp.get("ok"):
                ext.chat_mode = "Task"
                state.config["gemini_mode"] = "task"
                save_config(state.config)
                await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})
                yield build_gemini_chunk(
                    "已锁定并确认 Gemini Web 为 **`Task`** 模式。",
                    finish_reason="STOP",
                    model_version=model_alias,
                )
            else:
                yield build_gemini_chunk(
                    f"Could not enforce Task mode: {resp.get('error') or 'toggle button not found on page'}",
                    finish_reason="STOP",
                    model_version=model_alias,
                )
        except Exception as exc:
            yield build_gemini_chunk(f"Mode switch failed: `{exc}`", finish_reason="STOP", model_version=model_alias)
        return

    # 3.6) /history (aliases /chats, /resume) — list or switch to a historical Gemini Web conversation
    if directive.command == "history":
        target_chat = directive.arg.strip()
        if not target_chat:
            try:
                resp = await state.send_ext_request(ext, {"type": "LIST_CONVERSATIONS"}, timeout_s=15.0)
                items = resp.get("items") or []
                if not items:
                    yield build_gemini_chunk(
                        "未在左侧边栏找到历史会话（请确认已登录 `https://gemini.google.com/app` 且至少有一条历史对话）。",
                        finish_reason="STOP",
                        model_version=model_alias,
                    )
                    return
                lines = ["**Gemini 网页端最近历史会话：**\n"]
                for idx, it in enumerate(items, start=1):
                    mark = " *(当前)*" if it.get("active") else ""
                    title = str(it.get("title") or it.get("id") or "Untitled")
                    lines.append(f"{idx}. **{title}**{mark}")
                lines.append("\n输入 `/history <序号>`（例如 `/history 2`）或 `/resume <关键词>` 即可切换并续接该历史会话。")
                yield build_gemini_chunk("\n".join(lines), finish_reason="STOP", model_version=model_alias)
            except Exception as exc:
                yield build_gemini_chunk(f"获取历史会话列表失败: `{exc}`", finish_reason="STOP", model_version=model_alias)
            return
        else:
            try:
                # A history switch mutates the live browser tab and the session counters, so it must
                # serialize against a concurrent generation on the same slot. When the lock is held
                # (this very turn is running inside slot_0) we fall back to a read-only inspection
                # instead of silently racing the active Task.
                norm_skey = normalize_session_key(session_key)
                if norm_skey and state.slot_pool.max_slots > 1:
                    hist_res = state.slot_pool.reserve(norm_skey)
                    if hist_res.slot is None:
                        yield build_gemini_chunk(
                            f"**Session `{norm_skey}` is busy or all slots are occupied.** Please wait and retry `/resume`.",
                            finish_reason="STOP",
                            model_version=model_alias,
                        )
                        return
                    hist_slot = hist_res.slot
                    read_only_mode = False
                    async with hist_slot.lock:
                        if hist_res.needs_window and not hist_slot.is_primary:
                            win_ok, win_err = await _ensure_slot_window(ext, hist_slot, new_chat=False)
                            if not win_ok:
                                yield build_gemini_chunk(
                                    f"**Failed to open background slot `{hist_slot.slot_id}`:** {win_err}",
                                    finish_reason="STOP",
                                    model_version=model_alias,
                                )
                                return
                        ok_sw, resp, _err_sw = await _resume_conversation_on_slot(ext, hist_slot, target_chat)
                        if not ok_sw and not resp:
                            resp = {"ok": False, "error": _err_sw}
                else:
                    switch_lock = state.turn_lock if state.slot_pool.primary.lock is state.turn_lock else state.slot_pool.primary.lock
                    read_only_mode = state.turn_lock.locked() or switch_lock.locked()
                    if read_only_mode:
                        resp = await state.send_ext_request(
                            ext,
                            {"type": "OPEN_CONVERSATION", "target": target_chat, "readOnly": True},
                            timeout_s=35.0,
                        )
                    else:
                        async with switch_lock:
                            resp = await state.send_ext_request(
                                ext,
                                {"type": "OPEN_CONVERSATION", "target": target_chat},
                                timeout_s=35.0,
                            )
                            if resp.get("ok"):
                                item = resp.get("item") or {}
                                state.session.reset()
                                user_turn_count = int(resp.get("userTurnCount") or 0)
                                if user_turn_count > 0:
                                    state.session.turn_count = user_turn_count
                                _update_extension_conversation_meta(
                                    ext,
                                    url=str(item["url"]) if item.get("url") else None,
                                    conversation_id=str(item.get("id") or "") if item.get("id") is not None else None,
                                    conversation_title=str(item.get("title") or target_chat),
                                    is_new_chat=False,
                                    prefer_provided_title=True,
                                )
                if resp.get("ok"):
                    item = resp.get("item") or {}
                    if not read_only_mode:
                        await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})
                    title_disp = item.get("title") or target_chat
                    out_parts = [
                        f"已读取历史会话（只读，未打断当前运行中的 Task）：**{title_disp}**"
                        if read_only_mode
                        else f"已切换到历史会话：**{title_disp}**"
                    ]
                    last_prompt = str(resp.get("lastUserPrompt") or "").replace("\r\n", "\n").strip()
                    last_reply = str(resp.get("lastReply") or "").strip()
                    last_reply_chars = int(resp.get("lastReplyChars") or 0)
                    last_turn_files = list(resp.get("lastTurnGeneratedFiles") or [])
                    has_images_in_last_turn = int(resp.get("hasImagesInLastTurn") or 0)
                    phase = str(resp.get("phase") or "").strip()
                    if not last_reply and phase != "empty" and ("lastReply" not in resp or int(resp.get("responseCount") or 0) > 0):
                        try:
                            inspect_target = str(item.get("id") or target_chat) if read_only_mode else ""
                            prog_resp = await state.send_ext_request(
                                ext,
                                {"type": "INSPECT_CONVERSATION_PROGRESS", "target": inspect_target, "full": True, "exact": True},
                                timeout_s=10.0,
                            )
                            prog = (prog_resp.get("progress") if isinstance(prog_resp, dict) else None) or {}
                            if isinstance(prog, dict):
                                last_reply = str(prog.get("answerPreview") or "").strip()
                                last_reply_chars = int(prog.get("answerChars") or len(last_reply))
                                if not last_prompt:
                                    last_prompt = str(prog.get("lastUserPrompt") or "").replace("\r\n", "\n").strip()
                                if not last_turn_files:
                                    last_turn_files = list(prog.get("lastTurnGeneratedFiles") or [])
                                if not has_images_in_last_turn:
                                    has_images_in_last_turn = int(prog.get("hasImagesInLastTurn") or 0)
                                if not phase:
                                    phase = str(prog.get("phase") or "").strip()
                        except Exception:
                            pass
                    if last_prompt:
                        prompt_lines = last_prompt.splitlines()
                        if len(prompt_lines) == 1:
                            out_parts.append(f"\n> **上一条提问：** {prompt_lines[0]}")
                        else:
                            quoted = "\n".join(f"> {ln}" if ln else ">" for ln in prompt_lines)
                            out_parts.append(f"\n> **上一条提问：**\n{quoted}")
                    if last_reply:
                        out_parts.append("\n### Gemini 最后一条回复\n\n" + _close_unbalanced_fences(last_reply))
                        if last_reply_chars > len(last_reply):
                            out_parts.append("\n*(内容过长已截断；输入 `/progress --full` 可查看最新摘要)*")
                    elif phase in {"thinking", "generating", "tool_call", "waiting_approval", "waiting_response"}:
                        out_parts.append(f"\n*(当前会话仍在进行中：`{phase}`，可输入 `/progress` 查看实时进度)*")
                    else:
                        out_parts.append("\n*(该历史会话暂无可显示的 Gemini 回复内容)*")
                    if last_turn_files:
                        file_names = "、".join(
                            f"`{str(f.get('filename') or 'file')}`"
                            for f in last_turn_files
                            if isinstance(f, dict)
                        )
                        if file_names:
                            out_parts.append(f"\n> **该回复包含生成文件：** {file_names}（可输入 `/download` 下载）")
                    if has_images_in_last_turn > 0:
                        out_parts.append(f"\n> **该回复包含图片：** {has_images_in_last_turn} 张")

                    if read_only_mode:
                        out_parts.append("\n\n---\n当前仍有 Task 运行中，本次仅只读查看历史内容；如需切换会话，请等待当前 Task 完成。")
                    else:
                        out_parts.append("\n\n---\n接下来直接输入消息即可在该历史会话中继续对话。")
                    if not read_only_mode and not full_history_brief:
                        out_parts = [f"已切换到历史会话：**{title_disp}**"]
                    yield build_gemini_chunk(
                        "\n".join(out_parts),
                        finish_reason="STOP",
                        model_version=model_alias,
                    )
                else:
                    yield build_gemini_chunk(
                        f"切换历史会话失败：{resp.get('error') or '未找到匹配会话'}",
                        finish_reason="STOP",
                        model_version=model_alias,
                    )
            except Exception as exc:
                yield build_gemini_chunk(f"切换历史会话失败: `{exc}`", finish_reason="STOP", model_version=model_alias)
            return

    # 3.7) /download — list or download generated files from current Gemini Web chat
    if directive.command == "download":
        op, selector = _parse_download_selector(directive.arg)
        dl_slot = state.slot_pool.find_by_session_key(session_key) if session_key else None
        if op == "list":
            try:
                list_payload = _attach_slot_target({"type": "LIST_GENERATED_FILES"}, dl_slot)
                resp = await state.send_ext_request(ext, list_payload, timeout_s=20.0)
                items = resp.get("files") or []
                if not items:
                    yield build_gemini_chunk(
                        "当前 Gemini 对话中未检测到可下载的生成文件。",
                        finish_reason="STOP",
                        model_version=model_alias,
                    )
                    return
                lines = ["**当前 Gemini 对话中的可下载文件：**\n"]
                for it in items:
                    idx = it.get("index")
                    fname = str(it.get("filename") or "gemini_file")
                    ftype = str(it.get("fileType") or "").strip()
                    tidx = it.get("turnIndex")
                    meta_bits = [b for b in [ftype, f"turn {tidx}" if tidx else ""] if b]
                    meta_str = f" *({', '.join(meta_bits)})*" if meta_bits else ""
                    lines.append(f"{idx}. `{fname}`{meta_str}")
                lines.append("\n输入 `/download` 下载最新文件，`/download <序号|文件名>` 指定下载，或 `/download all` 下载全部。")
                yield build_gemini_chunk("\n".join(lines), finish_reason="STOP", model_version=model_alias)
            except Exception as exc:
                yield build_gemini_chunk(f"获取可下载文件列表失败: `{exc}`", finish_reason="STOP", model_version=model_alias)
            return

        try:
            dl_payload = _attach_slot_target(
                {"type": "DOWNLOAD_GENERATED_FILES", "selector": selector},
                dl_slot,
            )
            async with state.download_lock:
                resp = await state.send_ext_request(
                    ext,
                    dl_payload,
                    timeout_s=90.0,
                )
            saved_recs = await _save_extension_files(resp.get("files") or [])
            errors = [str(e) for e in (resp.get("errors") or []) if e]
            if not saved_recs:
                err_msg = resp.get("error") or (errors[0] if errors else "未在当前对话找到匹配的生成文件。")
                yield build_gemini_chunk(f"下载失败：{err_msg}", finish_reason="STOP", model_version=model_alias)
                return
            await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})
            lines = [f"### 已下载 {len(saved_recs)} 个文件到本地\n"]
            for rec in saved_recs:
                sz = _format_bytes(int(rec.get("size_bytes") or 0))
                lines.append(f"- [{rec['filename']} ({sz})]({rec['file_url']}) — `{rec['path']}`")
            if errors:
                lines.append("\n**部分文件下载失败：**")
                for e in errors:
                    lines.append(f"- `{e}`")
            yield build_gemini_chunk("\n".join(lines), finish_reason="STOP", model_version=model_alias)
        except Exception as exc:
            yield build_gemini_chunk(f"下载生成文件失败: `{exc}`", finish_reason="STOP", model_version=model_alias)
        return

    # Serialize chat mutations / generations per slot (primary slot_0 uses state.turn_lock;
    # named sessions get independent background window slots so multiple headless agents run in parallel).
    # Never raise HTTPException inside an already-started StreamingResponse generator!
    reservation = state.slot_pool.reserve(session_key)
    if reservation.slot is None:
        if reservation.busy_reason.startswith("session_busy:"):
            skey = reservation.busy_reason.split(":", 1)[1]
            busy_msg = (
                f"**Session `{skey}` is busy generating another response.** "
                "Please wait for it to finish or pass a different `--session`."
            )
        elif reservation.busy_reason.startswith("pool_exhausted:"):
            cap = reservation.busy_reason.split(":", 1)[1]
            busy_msg = (
                f"**All Gemini Web window slots (max {cap}) are currently busy.** "
                "Please wait for a running turn to finish or raise `pool.max_slots` in config.json."
            )
        else:
            busy_msg = "**Gemini Web tab is busy generating another response.** Please wait a moment and try again."
        yield build_gemini_chunk(
            busy_msg,
            finish_reason="STOP",
            model_version=model_alias,
        )
        return

    slot = reservation.slot
    slot_session = slot.session
    async with slot.lock:
        ext = state.get_active_extension()
        if ext is None:
            yield build_gemini_chunk(
                "**Gemini Web Bridge is not connected.** The selected profile is offline.",
                finish_reason="STOP",
                model_version=model_alias,
            )
            return

        if reservation.needs_window and not slot.is_primary:
            win_ok, win_err = await _ensure_slot_window(
                ext, slot, new_chat=(reservation.needs_new_chat and not resume_target)
            )
            if not win_ok:
                hint = ""
                if "Unsupported bridge command" in str(win_err):
                    hint = "（浏览器扩展仍为旧版，待现有任务结束后在 CLI 输入 `/reload` 一键热重载扩展，或在 `chrome://extensions` 点击刷新后重试）"
                yield build_gemini_chunk(
                    f"**Failed to open background slot `{slot.slot_id}`:** {win_err}{hint}",
                    finish_reason="STOP",
                    model_version=model_alias,
                )
                return

        if resume_target and directive.command != "new":
            ok_res, _res_resp, res_err = await _resume_conversation_on_slot(ext, slot, resume_target)
            if not ok_res:
                yield build_gemini_chunk(
                    f"**Failed to resume conversation `{resume_target}`:** {res_err}",
                    finish_reason="STOP",
                    model_version=model_alias,
                )
                return

        # 4) /new or /new <prompt>
        if directive.command == "new":
            try:
                new_payload: Dict[str, Any] = {"type": "NEW_CHAT"}
                if not slot.is_primary and slot.tab_id:
                    new_payload["tabId"] = slot.tab_id
                    new_payload["slotId"] = slot.slot_id
                opened = await state.send_ext_request(ext, new_payload, timeout_s=45.0)
                if opened.get("type") != "NEW_CHAT_DONE" or not opened.get("ok"):
                    detail = str(opened.get("error") or "Could not open a fresh Gemini Web conversation.")[:200]
                    yield build_gemini_chunk(f"Failed to open new chat: {detail}", finish_reason="STOP", model_version=model_alias)
                    return
            except Exception as exc:
                yield build_gemini_chunk(f"Failed to open new chat: `{exc}`", finish_reason="STOP", model_version=model_alias)
                return
            if slot.is_primary:
                _reset_extension_to_new_chat(ext, str(opened.get("url") or ""))
            else:
                slot.url = str(opened.get("url") or "")
                slot.conversation_id = ""
                slot.conversation_title = "New Chat"
                if slot.session_key:
                    state.slot_pool.forget_session(slot.session_key)
            slot_session.reset()
            slot_session.pending_handoff_brief = ""
            # Re-apply the configured default Chat/Task mode immediately on the
            # fresh chat (Gemini's pill toggle falls back to Chat otherwise).
            applied_mode = await apply_default_mode_to_new_chat(ext) if slot.is_primary else ""
            mode_note = f" Default mode set to **{applied_mode}**." if applied_mode else ""
            await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})
            if not directive.arg and not parsed.images:
                yield build_gemini_chunk(
                    "Opened a fresh Gemini Web chat and reset session counters to 0." + mode_note,
                    finish_reason="STOP", model_version=model_alias,
                )
                return
            # Fall through to send the remaining prompt
            prompt_to_send = directive.arg
            apply_prefix = _should_apply_prefix(None)
        # 5) /handoff or /handoff <next_prompt>
        elif directive.command == "handoff":
            yield build_gemini_chunk("> [Handoff: summarizing current chat before rolling over...]\n\n", model_version=model_alias)
            ok, summary_or_err, handoff_path = await perform_handoff(ext, slot)
            if not ok:
                yield build_gemini_chunk(f"**Handoff failed:** {summary_or_err}", finish_reason="STOP", model_version=model_alias)
                return
            file_link = f"file:///{Path(handoff_path).as_posix()}"
            if not directive.arg and not parsed.images:
                msg = (
                    f"### Session Handoff Complete\n"
                    f"- Saved brief: [{Path(handoff_path).name}]({file_link})\n"
                    f"- Opened a fresh Gemini Web chat and reset counters to `0`.\n"
                    f"- Your next turn will automatically receive this handoff brief.\n\n"
                    f"---\n{summary_or_err}"
                )
                yield build_gemini_chunk(msg, finish_reason="STOP", model_version=model_alias)
                return
            # Immediately seed the fresh chat with brief + next_prompt
            yield build_gemini_chunk(
                f"> [Handoff saved to [{Path(handoff_path).name}]({file_link}); continuing in fresh chat...]\n\n",
                model_version=model_alias,
            )
            brief = slot_session.pending_handoff_brief
            slot_session.pending_handoff_brief = ""
            prompt_to_send = f"[Session Handoff Brief]\n{brief}\n\n[User Request]\n{directive.arg}"
            apply_prefix = _should_apply_prefix(None)
        else:
            # Normal turn or /raw, /web, /mcp
            if directive.command == "raw":
                prompt_to_send = directive.arg
                apply_prefix = False
            elif directive.command == "web":
                prompt_to_send = (
                    "Use native Google Search to find accurate, up-to-date information and include clickable "
                    "Markdown citation links for your sources.\n\n"
                    f"{directive.arg}"
                )
                apply_prefix = False
            else:
                prompt_to_send = parsed.text
                apply_prefix = _should_apply_prefix(None)

            # Preserve external client context (e.g. T3 Code / stateless API clients):
            # - Inject concise systemInstruction on turn 0 (or whenever full history is re-seeded)
            # - Inject prior conversation history when client sends multi-turn contents into a
            #   fresh or out-of-sync Gemini Web chat
            context_blocks: List[str] = []
            need_history = bool(
                parsed.history_text
                and (slot_session.turn_count == 0 or parsed.history_turns > slot_session.turn_count * 2 + 1)
            )
            if parsed.system_text and (slot_session.turn_count == 0 or need_history):
                context_blocks.append(f"[System Context]\n{parsed.system_text}")
            if need_history:
                context_blocks.append(f"[Previous Conversation Context]\n{parsed.history_text}")
            if context_blocks:
                prompt_to_send = "\n\n".join(context_blocks) + f"\n\n[Current User Request]\n{prompt_to_send}"

            # If a previous /handoff queued a brief, prepend it once on the fresh chat
            if slot_session.pending_handoff_brief:
                brief = slot_session.pending_handoff_brief
                slot_session.pending_handoff_brief = ""
                prompt_to_send = f"[Session Handoff Brief]\n{brief}\n\n[User Request]\n{prompt_to_send}"

        # Execute the turn on Gemini Web
        usage_meta = {"promptTokenCount": estimate_tokens(prompt_to_send), "candidatesTokenCount": 0, "totalTokenCount": estimate_tokens(prompt_to_send)}
        async for ev in execute_web_turn(
            ext,
            prompt_to_send,
            parsed.images,
            apply_prefix=apply_prefix,
            new_chat=False,
            model_alias=model_alias,
            slot=slot,
            turn_timeout_s=turn_timeout_s,
        ):
            if ev["kind"] == "thought":
                yield build_gemini_chunk(ev["text"], thought=True, model_version=model_alias)
            elif ev["kind"] == "delta":
                yield build_gemini_chunk(ev["text"], model_version=model_alias)
            elif ev["kind"] == "error":
                code = ev.get("code", "error")
                hint = ""
                if code == "context_limit":
                    hint = "\n\n> Your last prompt was cached. Run `/handoff` or `/new` to open a fresh chat and continue cleanly."
                elif code in {"captcha_required", "throttled"}:
                    hint = (
                        "\n\n> Google is challenging this session. Stop automating, open the Gemini Web tab "
                        "and complete the check by hand before sending anything else — retrying "
                        "automatically here is what turns a soft limit into a real block."
                    )
                yield build_gemini_chunk(
                    format_turn_error(code, str(ev.get('error') or "Unknown Gemini Web error"), hint),
                    finish_reason="STOP",
                    usage_metadata=usage_meta,
                    model_version=model_alias,
                )
                return
            elif ev["kind"] == "done":
                in_t = int(ev.get("in_tokens") or 0)
                out_t = int(ev.get("out_tokens") or 0)
                usage_meta = {
                    "promptTokenCount": in_t,
                    "candidatesTokenCount": out_t,
                    "totalTokenCount": in_t + out_t,
                }
                yield build_gemini_chunk(
                    "",
                    finish_reason="STOP",
                    usage_metadata=usage_meta,
                    model_version=model_alias,
                )
                return


def _should_apply_prefix(override: Optional[bool]) -> bool:
    """Whether to inject the user's extra prefix on this turn.

    The MCP chip modes (always/first_turn/manual) are gone; with only a free-form
    prefix left, the rule is: apply it when the user actually set some text.
    """
    if override is not None:
        return override
    return bool(state.resolve_prefix_settings().get("text"))


_SSE_KEEPALIVE = object()


async def _iter_with_keepalive(
    agen: AsyncGenerator[Any, None],
    interval_s: float = 15.0,
) -> AsyncGenerator[Any, None]:
    """Yield items from an async generator, emitting _SSE_KEEPALIVE during silent intervals."""
    pending: Optional[asyncio.Task[Any]] = None
    try:
        while True:
            if pending is None:
                pending = asyncio.create_task(agen.__anext__())
            done, _ = await asyncio.wait({pending}, timeout=interval_s)
            if not done:
                yield _SSE_KEEPALIVE
                continue
            task = pending
            pending = None
            try:
                item = task.result()
            except StopAsyncIteration:
                break
            yield item
    finally:
        if pending is not None and not pending.done():
            pending.cancel()
            with suppress(asyncio.CancelledError, StopAsyncIteration, Exception):
                await pending
        with suppress(Exception):
            await agen.aclose()


# ------------------------------------------------------------------ Gemini API


@app.get("/v1beta/models")
async def list_gemini_models_v1beta(request: Request) -> JSONResponse:
    verify_api_auth(request)
    return JSONResponse({"models": DEFAULT_MODELS})


@app.get("/v1/models")
async def list_models_v1(request: Request) -> JSONResponse:
    verify_api_auth(request)
    # Return standard OpenAI format for Bearer-auth clients (Cline, Aider, Cherry Studio, etc.);
    # keep Gemini format when explicitly called with x-goog-api-key.
    if request.headers.get("x-goog-api-key") and not request.headers.get("authorization"):
        return JSONResponse({"models": DEFAULT_MODELS})
    return JSONResponse(build_openai_models_response())


@app.post("/v1/chat/completions")
async def openai_chat_completions(request: Request):
    verify_api_auth(request)
    try:
        body = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid JSON body: {exc}")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Request body must be a JSON object.")
    model_name = str(body.get("model") or "gemini-web").strip() or "gemini-web"
    stream = bool(body.get("stream", False))
    stream_opts = body.get("stream_options") or {}
    include_usage = bool(isinstance(stream_opts, dict) and stream_opts.get("include_usage"))

    gemini_body = openai_chat_to_gemini_body(body)
    session_key = _extract_request_session_key(request)
    resume_target = _extract_request_resume_target(request)
    turn_timeout_s = _extract_request_timeout_s(request)
    completion_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    created = int(time.time())

    if stream:
        async def openai_sse_gen() -> AsyncGenerator[str, None]:
            sent_role = False
            last_usage: Optional[Dict[str, int]] = None
            async for chunk in _iter_with_keepalive(
                stream_turn_chunks(gemini_body, model_name, session_key=session_key, resume_target=resume_target, turn_timeout_s=turn_timeout_s)
            ):
                if chunk is _SSE_KEEPALIVE:
                    yield ": keepalive\n\n"
                    continue
                if chunk.get("usageMetadata"):
                    last_usage = chunk["usageMetadata"]
                cands = chunk.get("candidates") or []
                if not cands:
                    continue
                parts = (cands[0].get("content") or {}).get("parts") or []
                for p in parts:
                    if not isinstance(p, dict):
                        continue
                    txt = p.get("text") or ""
                    if not txt:
                        continue
                    role_val = "assistant" if not sent_role else None
                    sent_role = True
                    if p.get("thought"):
                        frame = build_openai_stream_chunk(
                            completion_id,
                            model_name,
                            created,
                            reasoning_content=txt,
                            role=role_val,
                        )
                    else:
                        frame = build_openai_stream_chunk(
                            completion_id,
                            model_name,
                            created,
                            content=txt,
                            role=role_val,
                        )
                    yield format_openai_sse_frame(frame)

            yield format_openai_sse_frame(
                build_openai_stream_chunk(
                    completion_id,
                    model_name,
                    created,
                    finish_reason="stop",
                    usage_metadata=last_usage if include_usage else None,
                )
            )
            yield format_openai_sse_done()

        return StreamingResponse(
            openai_sse_gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    answer_parts: List[str] = []
    thought_parts: List[str] = []
    last_usage: Optional[Dict[str, int]] = None
    async for chunk in stream_turn_chunks(gemini_body, model_name, session_key=session_key, resume_target=resume_target, turn_timeout_s=turn_timeout_s):
        if chunk.get("usageMetadata"):
            last_usage = chunk["usageMetadata"]
        cands = chunk.get("candidates") or []
        if not cands:
            continue
        parts = (cands[0].get("content") or {}).get("parts") or []
        for p in parts:
            if not isinstance(p, dict):
                continue
            txt = p.get("text") or ""
            if not txt:
                continue
            if p.get("thought"):
                thought_parts.append(txt)
            else:
                answer_parts.append(txt)

    return JSONResponse(
        build_openai_chat_completion(
            model=model_name,
            content="".join(answer_parts),
            reasoning_content="".join(thought_parts),
            usage_metadata=last_usage,
            completion_id=completion_id,
        )
    )


@app.get("/v1beta/models/{model_name}")
@app.get("/v1/models/{model_name}")
async def get_gemini_model(model_name: str, request: Request) -> JSONResponse:
    verify_api_auth(request)
    for m in DEFAULT_MODELS:
        if m["name"] == f"models/{model_name}" or m["name"] == model_name:
            return JSONResponse(m)
    return JSONResponse(
        {
            "name": f"models/{model_name}",
            "version": "1.0",
            "displayName": f"Gemini Web Bridge ({model_name})",
            "inputTokenLimit": 1048576,
            "outputTokenLimit": 65536,
            "supportedGenerationMethods": ["generateContent", "streamGenerateContent", "countTokens"],
        }
    )


@app.post("/v1beta/models/{model_action:path}")
@app.post("/v1/models/{model_action:path}")
async def handle_gemini_model_action(model_action: str, request: Request):
    verify_api_auth(request)
    if ":" not in model_action:
        raise HTTPException(status_code=404, detail="Unsupported model endpoint.")
    model_name, action = model_action.rsplit(":", 1)
    try:
        body = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid JSON body: {exc}")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Request body must be a JSON object.")
    session_key = _extract_request_session_key(request)
    resume_target = _extract_request_resume_target(request)
    turn_timeout_s = _extract_request_timeout_s(request)
    # The TUI sends 0 when it will render the conversation itself.
    full_history_brief = str(request.headers.get("X-Bridge-Full-Prompt") or "").strip() != "0"

    if action == "countTokens":
        parsed = extract_latest_user_turn(body)
        return JSONResponse({"totalTokens": estimate_tokens(parsed.text) + len(parsed.images) * 258})

    if action == "streamGenerateContent":
        alt = (request.query_params.get("alt") or "").lower()
        if alt == "sse":
            async def sse_gen() -> AsyncGenerator[str, None]:
                async for chunk in _iter_with_keepalive(
                    stream_turn_chunks(
                        body,
                        model_name,
                        session_key=session_key,
                        resume_target=resume_target,
                        turn_timeout_s=turn_timeout_s,
                        full_history_brief=full_history_brief,
                    )
                ):
                    if chunk is _SSE_KEEPALIVE:
                        yield ": keepalive\n\n"
                        continue
                    yield format_sse_frame(chunk)

            return StreamingResponse(
                sse_gen(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )
        else:
            # JSON array stream fallback
            async def json_arr_gen() -> AsyncGenerator[str, None]:
                yield "["
                first = True
                async for chunk in stream_turn_chunks(
                    body,
                    model_name,
                    session_key=session_key,
                    resume_target=resume_target,
                    turn_timeout_s=turn_timeout_s,
                    full_history_brief=full_history_brief,
                ):
                    if not first:
                        yield ",\n"
                    first = False
                    yield json.dumps(chunk, ensure_ascii=False)
                yield "]"

            return StreamingResponse(json_arr_gen(), media_type="application/json")

    if action == "generateContent":
        texts: List[str] = []
        last_usage: Optional[Dict[str, int]] = None
        async for chunk in stream_turn_chunks(
            body,
            model_name,
            session_key=session_key,
            resume_target=resume_target,
            turn_timeout_s=turn_timeout_s,
            full_history_brief=full_history_brief,
        ):
            cands = chunk.get("candidates") or []
            if cands:
                parts = (cands[0].get("content") or {}).get("parts") or []
                for p in parts:
                    if isinstance(p, dict) and p.get("text") and not p.get("thought"):
                        texts.append(p["text"])
            if chunk.get("usageMetadata"):
                last_usage = chunk["usageMetadata"]
        return JSONResponse(
            build_gemini_chunk(
                "".join(texts),
                finish_reason="STOP",
                usage_metadata=last_usage,
                model_version=model_name,
            )
        )

    raise HTTPException(status_code=404, detail=f"Unknown Gemini action: {action}")


# --------------------------------------------------------------- Extension WS


@app.websocket("/ws/extension")
async def extension_websocket(ws: WebSocket) -> None:
    token = ws.query_params.get("token") or ""
    if not token or not secrets.compare_digest(token, state.token):
        await ws.close(code=4001, reason="Unauthorized")
        return

    await ws.accept()
    profile_id = (ws.query_params.get("profileId") or "").strip()
    active_profile = state.active_profile_id()

    # --- Single-account enforcement ------------------------------------------------------------
    # Only the active account may speak. A missing id used to fall back to the active profile,
    # and any *configured* id used to be accepted and then evict the real connection. Both let a
    # stale window (shared bootstrap, or a second profile that still has the token) take over.
    # Reject those with 4003 and leave the current socket alone.
    if not profile_id or profile_id != active_profile:
        logger.warning(
            "Rejecting extension profile_id=%r (active: %s)",
            profile_id or "<missing>",
            active_profile,
        )
        await ws.close(
            code=4003,
            reason=f"Profile '{profile_id or ''}' is not the active account.",
        )
        return

    # Pop and register under the lock, before any await. Awaiting close() here used to yield
    # and let a second handshake register alongside the first.
    async with state.extension_connect_lock:
        evicted_conns = []
        for old_id in list(state.extensions):
            old_conn = state.extensions.pop(old_id, None)
            if old_conn is None:
                continue
            evicted_conns.append(old_conn)
            for req_id, owner_id in list(state.pending_request_owners.items()):
                if owner_id == old_id:
                    fut = state.pending_requests.get(req_id)
                    if fut is not None and not fut.done():
                        fut.set_exception(ConnectionError("Extension evicted: another account connected"))
        conn = ExtensionConnection(
            ws=ws,
            client_id="ext_" + uuid.uuid4().hex[:8],
            profile_id=profile_id,
        )
        state.extensions[conn.client_id] = conn
        evicted = [c.client_id for c in evicted_conns]
    for old_conn in evicted_conns:
        logger.warning(
            "Evicting previous extension connection client_id=%s profile_id=%s "
            "(single-account policy: new client_id will be registered)",
            old_conn.client_id,
            old_conn.profile_id,
        )
        try:
            await old_conn.ws.close(code=4004, reason="Another account connected; only one account is allowed.")
        except Exception as exc:
            logger.debug("Failed to close evicted extension ws: %s", exc)
    if evicted:
        logger.warning(
            "Extension connected as profile_id=%s client_id=%s; %d previous connection(s) evicted",
            conn.profile_id,
            conn.client_id,
            len(evicted),
        )
    else:
        logger.info("Extension connected: client_id=%s profile_id=%s", conn.client_id, conn.profile_id)
    await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})

    # Post-connect automation:
    # 1) Immediately switch to configured default mode (e.g. Task) on a fresh /app page
    # 2) Auto-sync official Gemini Web Usage limits shortly after connect
    async def _initial_post_connect_sync(c: ExtensionConnection) -> None:
        # Wait briefly for initial HELLO/editor_ready
        for _ in range(15):
            await asyncio.sleep(0.4)
            if c.client_id not in state.extensions:
                return
            if c.editor_ready or c.url:
                break

        desired_mode = "task"
        if (
            desired_mode in {"chat", "task"}
            and c.chat_mode.lower() != desired_mode
            and not state.turn_lock.locked()
            and (not c.url or c.url.rstrip("/").endswith("/app"))
        ):
            for _attempt in range(4):
                if c.client_id not in state.extensions or state.turn_lock.locked():
                    break
                if c.chat_mode.lower() == desired_mode:
                    break
                try:
                    logger.info("Auto-switching fresh Gemini Web tab to default mode=%s (attempt %d)", desired_mode, _attempt + 1)
                    resp = await state.send_ext_request(c, {"type": "SWITCH_CHAT_MODE", "target": desired_mode}, timeout_s=12.0)
                    if resp and resp.get("ok"):
                        c.chat_mode = str(resp.get("chatMode") or desired_mode.title())
                        await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})
                        break
                except Exception as exc:
                    logger.debug("Initial auto mode switch attempt failed: %s", exc)
                await asyncio.sleep(1.2)

        await asyncio.sleep(2.5)
        if c.client_id not in state.extensions:
            return
        pid = c.profile_id or state.active_profile_id()
        if pid in state.official_usage:
            return
        if state.turn_lock.locked():
            return
        try:
            logger.info("Auto-syncing official Usage limits for profile=%s", pid)
            await state.send_ext_request(c, {"type": "FETCH_OFFICIAL_USAGE"}, timeout_s=35.0)
        except Exception as exc:
            logger.debug("Initial auto usage sync skipped: %s", exc)

    post_sync_task = asyncio.create_task(_initial_post_connect_sync(conn))

    try:
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except Exception:
                continue

            conn.last_seen = time.time()
            mtype = msg.get("type")
            if mtype != "PING":
                logger.info("WS <- ext (%s): type=%s req=%s turn=%s", conn.client_id, mtype, msg.get("requestId"), msg.get("turnId"))

            if mtype == "PING":
                await ws.send_text(json.dumps({"type": "PONG", "ts": time.time()}))
                continue

            if mtype == "HELLO":
                if msg.get("clientId"):
                    # Keep key stable in dict while updating metadata
                    conn.version = str(msg.get("version") or conn.version)
                # profile_id is fixed at accept time. A later HELLO must not retarget this
                # socket onto another account.
                if msg.get("tabId") is not None:
                    conn.tab_id = msg.get("tabId")
                if (
                    msg.get("url") is not None
                    or msg.get("conversationId") is not None
                    or msg.get("conversationTitle") is not None
                    or "isNewChat" in msg
                ):
                    _update_extension_conversation_meta(
                        conn,
                        url=str(msg["url"]) if msg.get("url") is not None else None,
                        conversation_id=str(msg["conversationId"]) if msg.get("conversationId") is not None else None,
                        conversation_title=str(msg["conversationTitle"]) if msg.get("conversationTitle") is not None else None,
                        is_new_chat=msg.get("isNewChat") if "isNewChat" in msg else None,
                    )
                if msg.get("activeModel") is not None:
                    conn.active_model = str(msg.get("activeModel") or "")
                if msg.get("thinkingLevel") is not None:
                    conn.thinking_level = str(msg.get("thinkingLevel") or "")
                if msg.get("chatMode"):
                    incoming_mode = str(msg.get("chatMode"))
                    # Never let a stale fallback "Chat" overwrite "Task" while inside a /app/<id> conversation
                    if not (
                        conn.chat_mode == "Task"
                        and incoming_mode == "Chat"
                        and conn.url
                        and not conn.url.rstrip("/").endswith("/app")
                    ):
                        conn.chat_mode = incoming_mode
                if isinstance(msg.get("availableModels"), list) and msg["availableModels"]:
                    conn.available_models = [str(x) for x in msg["availableModels"]]
                if isinstance(msg.get("availableThinkingLevels"), list) and msg["availableThinkingLevels"]:
                    conn.available_thinking_levels = [str(x) for x in msg["availableThinkingLevels"]]
                if isinstance(msg.get("aaStats"), dict):
                    conn.aa_stats = msg["aaStats"]
                if isinstance(msg.get("userTurns"), int) and msg["userTurns"] > state.session.turn_count:
                    # Auto-recognize existing turns if attached to an already-populated Gemini Web chat
                    state.session.turn_count = msg["userTurns"]
                    if state.session.est_input_tokens == 0:
                        state.session.est_input_tokens = msg["userTurns"] * 1200
                conn.editor_ready = bool(msg.get("editorReady", conn.editor_ready))
                req_id = msg.get("requestId")
                if req_id and req_id in state.pending_requests and not state.pending_requests[req_id].done():
                    state.pending_requests[req_id].set_result(msg)
                await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})
                continue

            if mtype == "OFFICIAL_USAGE":
                pid = conn.profile_id or state.active_profile_id()
                state.official_usage[pid] = msg
                req_id = msg.get("requestId")
                if req_id and req_id in state.pending_requests and not state.pending_requests[req_id].done():
                    state.pending_requests[req_id].set_result(msg)
                await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})
                continue

            if mtype == "QUOTA_NOTICE":
                pid = conn.profile_id or state.active_profile_id()
                state.quota_notices[pid] = {
                    "message": msg.get("message", ""),
                    "resetAt": msg.get("resetAt", ""),
                    "ts": datetime.now().isoformat(timespec="seconds"),
                }
                await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})
                continue

            if mtype in {"MODELS_LIST", "THINKING_RESULT", "CHAT_MODE_RESULT", "CONVERSATIONS_LIST", "CONVERSATION_OPENED", "CONVERSATION_PROGRESS", "STOP_TURN_RESULT", "DOM_INSPECT_RESULT", "NEW_CHAT_DONE", "UPLOAD_RESULT", "GENERATED_FILES_LIST", "DOWNLOAD_FILES_RESULT", "RELOAD_ACK", "SLOT_WINDOW_READY", "SLOT_WINDOW_CLOSED", "COMMAND_ERROR"}:
                if mtype == "MODELS_LIST":
                    if msg.get("activeModel"):
                        conn.active_model = str(msg["activeModel"])
                    if isinstance(msg.get("models"), list) and msg["models"]:
                        conn.available_models = [str(x) for x in msg["models"]]
                elif mtype == "THINKING_RESULT":
                    if msg.get("thinkingLevel"):
                        conn.thinking_level = str(msg["thinkingLevel"])
                    if msg.get("activeModel"):
                        conn.active_model = str(msg["activeModel"])
                    if isinstance(msg.get("levels"), list) and msg["levels"]:
                        conn.available_thinking_levels = [str(x) for x in msg["levels"]]
                elif mtype == "CHAT_MODE_RESULT" and msg.get("chatMode"):
                    conn.chat_mode = str(msg["chatMode"])
                req_id = msg.get("requestId")
                if req_id and req_id in state.pending_requests and not state.pending_requests[req_id].done():
                    state.pending_requests[req_id].set_result(msg)
                await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})
                continue

            # Turn-scoped streaming events
            turn_id = msg.get("turnId")
            if turn_id and turn_id in state.active_turn_queues:
                await state.active_turn_queues[turn_id].put(msg)

    except WebSocketDisconnect:
        logger.info("Extension disconnected: client_id=%s", conn.client_id)
    except Exception as exc:
        logger.warning("Extension WS error (%s): %s", conn.client_id, exc)
    finally:
        post_sync_task.cancel()
        state.extensions.pop(conn.client_id, None)
        # 扩展断连时立即唤醒该连接名下所有挂起的 RPC 请求，避免调用方干等超时
        for req_id, owner_id in list(state.pending_request_owners.items()):
            if owner_id == conn.client_id:
                fut = state.pending_requests.get(req_id)
                if fut is not None and not fut.done():
                    fut.set_exception(ConnectionError(f"Extension disconnected: {conn.client_id}"))
        await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})


# --------------------------------------------------------------- Companion UI


@app.get("/")
async def companion_index(request: Request) -> FileResponse:
    index_file = STATIC_DIR / "index.html"
    if not index_file.exists():
        raise HTTPException(status_code=404, detail="Companion UI not built yet.")
    resp = FileResponse(str(index_file))
    # The gwb_session cookie is equivalent to the API key, so it must never be handed to an
    # unauthenticated remote client. In strict mode (or on a non-loopback bind) the operator has
    # to obtain it explicitly through POST /api/companion/session with the bridge token.
    if should_issue_companion_cookie(request, state.config):
        resp.set_cookie(
            key=COMPANION_COOKIE_NAME,
            value=derive_companion_session_token(state.token),
            httponly=True,
            samesite="strict",
            path="/",
        )
    return resp


@app.post("/api/companion/session")
async def api_companion_session(request: Request) -> JSONResponse:
    """Explicitly exchange the bridge API key for the Companion HttpOnly session cookie."""
    supplied = extract_request_token(request)
    if not supplied or not hmac.compare_digest(supplied, state.token):
        raise HTTPException(status_code=401, detail="Invalid or missing bridge API key.")
    resp = JSONResponse({"ok": True})
    resp.set_cookie(
        key=COMPANION_COOKIE_NAME,
        value=derive_companion_session_token(state.token),
        httponly=True,
        samesite="strict",
        path="/",
    )
    return resp


@app.get("/media/{filename}")
async def serve_media(filename: str, request: Request) -> FileResponse:
    if is_strict_local_auth_enabled(state.config):
        verify_api_auth(request)
    target = state.media_store.resolve_safe_path(filename)
    if not target:
        raise HTTPException(status_code=404, detail="Media file not found.")
    if target.suffix.lower() in IMAGE_EXTS:
        return FileResponse(
            str(target),
            headers={"X-Content-Type-Options": "nosniff"},
        )
    # Non-image files (e.g. .html, .svg, .xml) must never render inline on the
    # Companion UI origin where the gwb_session cookie is scoped.
    from urllib.parse import quote as _url_quote

    ascii_name = (
        target.name.encode("ascii", "ignore").decode("ascii").replace('"', "_").replace("\\", "_")
        or "download"
    )
    utf8_name = _url_quote(target.name, safe="")
    return FileResponse(
        str(target),
        media_type="application/octet-stream",
        headers={
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox",
            "Content-Disposition": f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{utf8_name}",
        },
    )


@app.websocket("/ws/companion")
async def companion_websocket(ws: WebSocket) -> None:
    # A missing Origin header is what a non-browser (or a rebound DNS name) looks like, so in
    # strict mode require an explicit token/cookie instead of letting it straight through.
    if is_strict_local_auth_enabled(state.config) and not has_valid_bridge_credentials_ws(ws, state.token):
        await ws.close(code=1008)
        return
    origin = ws.headers.get("origin")
    ws_authed = has_valid_bridge_credentials_ws(ws, state.token)
    ws_host = (ws.headers.get("host") or "").strip()
    if origin and not _trusted_companion_origin(origin, ws_host if ws_authed else ""):
        await ws.close(code=1008)
        return
    await ws.accept()
    state.companions.append(ws)
    try:
        await ws.send_text(json.dumps({"type": "STATE", "state": state.snapshot()}, ensure_ascii=False))
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        if ws in state.companions:
            state.companions.remove(ws)


@app.get("/api/health")
async def api_health() -> JSONResponse:
    return JSONResponse(
        {
            "ok": True,
            "version": BRIDGE_VERSION,
            "min_extension_version": MIN_EXTENSION_VERSION,
            "extension_connected": state.get_active_extension() is not None,
            "active_profile": state.active_profile_id(),
            "uptime_s": int(time.time() - state.started_at),
        }
    )


@app.get("/api/update/check")
async def api_update_check(force: bool = False) -> JSONResponse:
    res = await asyncio.to_thread(
        check_for_updates,
        PROJECT_ROOT,
        current_version=BRIDGE_VERSION,
        config=state.config,
        force=force,
    )
    return JSONResponse(res.to_dict())


@app.post("/api/extension/reload")
async def api_reload_extension() -> JSONResponse:
    ext = state.get_active_extension()
    if not ext:
        raise HTTPException(status_code=503, detail="No Gemini browser extension connected.")
    from bridge import wsl_proc
    if wsl_proc.is_wsl():
        try:
            await asyncio.to_thread(wsl_proc.sync_wsl_extension_mirror, PROJECT_ROOT)
        except Exception as exc:
            logger.warning("Failed to sync WSL extension mirror before reload: %s", exc)
    old_client_id = ext.client_id
    old_version = ext.version
    try:
        resp = await state.send_ext_request(ext, {"type": "RELOAD_EXTENSION"}, timeout_s=5.0)
    except Exception as exc:
        return JSONResponse(
            {
                "ok": False,
                "reloaded": False,
                "reconnected": False,
                "old_version": old_version,
                "new_version": "",
                "error": f"扩展重载请求失败或超时: {exc}（可手动在 edge://extensions 点击刷新）",
            }
        )
    if not resp.get("ok"):
        return JSONResponse(
            {
                "ok": False,
                "reloaded": False,
                "reconnected": False,
                "old_version": old_version,
                "new_version": "",
                "error": str(resp.get("error") or "Extension rejected reload request."),
            }
        )

    deadline = time.monotonic() + 10.0
    reconnected = None
    while time.monotonic() < deadline:
        await asyncio.sleep(0.2)
        cur = state.get_active_extension()
        if cur is not None and cur.client_id != old_client_id and cur.version and cur.version != "unknown":
            reconnected = cur
            break

    if reconnected is not None:
        await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})
        return JSONResponse(
            {
                "ok": True,
                "reloaded": True,
                "reconnected": True,
                "old_version": old_version,
                "new_version": reconnected.version,
                "extension_outdated": is_extension_outdated(reconnected.version, MIN_EXTENSION_VERSION),
            }
        )
    return JSONResponse(
        {
            "ok": True,
            "reloaded": True,
            "reconnected": False,
            "old_version": old_version,
            "new_version": "",
            "error": "已触发扩展重载，但 10 秒内尚未检测到重连；请稍等数秒或检查扩展页。",
        }
    )


@app.get("/api/state")
async def api_state(request: Request) -> JSONResponse:
    enforce_read_api_auth(request, state.token, state.config)
    return JSONResponse(state.snapshot())


@app.post("/api/config")
async def api_update_config(request: Request) -> JSONResponse:
    try:
        patch = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload.")
    if not isinstance(patch, dict):
        raise HTTPException(status_code=400, detail="Expected JSON object.")

    for section in ("extra_prefix", "media", "stream", "handoff", "ui"):
        if section in patch and isinstance(patch[section], dict):
            cur = dict(state.config.get(section) or {})
            cur.update(patch[section])
            state.config[section] = cur
    if "gemini_mode" in patch:
        state.config["gemini_mode"] = "task"

    save_config(state.config)
    snap = state.snapshot()
    await state.broadcast_companion({"type": "STATE", "state": snap})
    return JSONResponse(snap)



@app.post("/api/models/list")
async def api_list_models() -> JSONResponse:
    ext = state.get_active_extension()
    if not ext:
        raise HTTPException(status_code=503, detail="Extension not connected.")
    resp = await state.send_ext_request(ext, {"type": "LIST_MODELS"}, timeout_s=15.0)
    return JSONResponse({"ok": True, "result": resp, "state": state.snapshot()})


@app.post("/api/models/switch")
async def api_switch_model(request: Request) -> JSONResponse:
    ext = state.get_active_extension()
    if not ext:
        raise HTTPException(status_code=503, detail="Extension not connected.")
    body = await _read_optional_json(request)
    target = str(body.get("target") or "").strip()
    if not target:
        raise HTTPException(status_code=400, detail="Missing target model name.")
    resp = await state.send_ext_request(ext, {"type": "SWITCH_MODEL", "target": target}, timeout_s=15.0)
    return JSONResponse({"ok": bool(resp.get("switched")), "result": resp, "state": state.snapshot()})


async def _read_optional_json(request: Request) -> Dict[str, Any]:
    raw = await request.body()
    if not raw or not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid JSON body: {exc}") from exc
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="Expected JSON object.")
    return data


@app.post("/api/thinking/switch")
async def api_switch_thinking(request: Request) -> JSONResponse:
    ext = state.get_active_extension()
    if not ext:
        raise HTTPException(status_code=503, detail="Extension not connected.")
    body = await _read_optional_json(request)
    target = str(body.get("target") or "").strip()
    resp = await state.send_ext_request(ext, {"type": "SWITCH_THINKING", "target": target}, timeout_s=15.0)
    return JSONResponse({"ok": bool(resp.get("ok")), "result": resp, "state": state.snapshot()})


@app.post("/api/mode/switch")
async def api_switch_chat_mode(request: Request) -> JSONResponse:
    ext = state.get_active_extension()
    if not ext:
        raise HTTPException(status_code=503, detail="Extension not connected.")
    body = await _read_optional_json(request)
    target = str(body.get("target") or "task").strip().lower()
    if target != "task":
        raise HTTPException(status_code=400, detail="Task mode is permanently locked; Chat mode is disabled.")
    resp = await state.send_ext_request(ext, {"type": "SWITCH_CHAT_MODE", "target": "task"}, timeout_s=12.0)
    if resp.get("ok"):
        ext.chat_mode = "Task"
        state.config["gemini_mode"] = "task"
        save_config(state.config)
        await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})
    return JSONResponse({"ok": bool(resp.get("ok")), "result": resp, "state": state.snapshot()})


def _find_macos_browser_pids(profile_dir: str) -> List[int]:
    """Find main browser PIDs strictly matching --user-data-dir=<profile_dir> without --type=."""
    from bridge.mac_proc import find_browser_pids_from_ps

    try:
        proc = subprocess.run(
            ["ps", "-ax", "-o", "pid=,command="],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception as exc:
        logger.warning("Failed to list processes on macOS: %s", exc)
        return []

    return find_browser_pids_from_ps(proc.stdout or "", profile_dir=Path(profile_dir))


def _control_macos_browser_visibility(profile_dir: str, action: str) -> Dict[str, Any]:
    """Hide/show/toggle dedicated Gemini browser windows on macOS via AppleScript (System Events)."""
    pids = _find_macos_browser_pids(profile_dir)
    if not pids:
        return {
            "ok": False,
            "windows": 0,
            "hidden": False,
            "error": "未找到当前账号对应的专用 Gemini 浏览器进程。(No matching Gemini browser process found.)",
        }

    pid_list_as = ", ".join(str(p) for p in pids)
    applescript = f"""
set targetPids to {{{pid_list_as}}}
set act to "{action}"
set matchedProcs to 0
set winCount to 0
set hiddenNow to false
tell application "System Events"
    set matchingProcesses to {{}}
    repeat with pidRef in targetPids
        set targetPid to contents of pidRef
        set matchingProcesses to matchingProcesses & (every application process whose unix id is targetPid)
    end repeat
    repeat with p in matchingProcesses
        set matchedProcs to matchedProcs + 1
        set isVis to visible of p
        if act is "hide" or (act is "toggle" and isVis is true) then
            set winCount to winCount + (count of windows of p)
            set visible of p to false
            set hiddenNow to true
        else
            set visible of p to true
            set frontmost of p to true
            set winCount to winCount + (count of windows of p)
            try
                repeat with w in windows of p
                    set pos to position of w
                    if (item 1 of pos) < -500 or (item 2 of pos) < -500 then
                        set position of w to {{120, 60}}
                    end if
                end repeat
            end try
            set hiddenNow to false
        end if
    end repeat
end tell
return "PROCS=" & matchedProcs & ";COUNT=" & winCount & ";HIDDEN=" & hiddenNow
"""
    try:
        proc = subprocess.run(
            ["osascript", "-e", applescript],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except Exception as exc:
        return {"ok": False, "windows": 0, "hidden": False, "error": str(exc)}

    stderr = (proc.stderr or "").strip()
    if proc.returncode != 0:
        low_err = stderr.lower()
        if any(
            tok in low_err
            for tok in ("-1719", "-25211", "not allowed assistive access", "assistive", "1002")
        ):
            return {
                "ok": False,
                "windows": 0,
                "hidden": False,
                "error": (
                    "macOS 辅助功能权限未授权：请在「系统设置 -> 隐私与安全性 -> 辅助功能」"
                    "中勾选当前终端（Terminal / iTerm2）或 Python 后重试。"
                    " (macOS Accessibility permission required in System Settings -> Privacy & Security -> Accessibility.)"
                ),
            }
        if any(tok in low_err for tok in ("-1743", "not authorized to send apple events", "not permitted")):
            return {
                "ok": False,
                "windows": 0,
                "hidden": False,
                "error": (
                    "macOS 自动化权限未授权：请在「系统设置 -> 隐私与安全性 -> 自动化」"
                    "中允许当前终端（Terminal / iTerm2）或 Python 控制 System Events 后重试。"
                    " (macOS Automation permission required for System Events in System Settings -> Privacy & Security -> Automation.)"
                ),
            }
        return {
            "ok": False,
            "windows": 0,
            "hidden": False,
            "error": stderr or f"osascript exited with code {proc.returncode}",
        }

    out = (proc.stdout or "").strip()
    m_procs = re.search(r"PROCS=(\d+)", out)
    m_cnt = re.search(r"COUNT=(\d+)", out)
    m_hid = re.search(r"HIDDEN=(true|false)", out, re.IGNORECASE)
    procs = int(m_procs.group(1)) if m_procs else (int(m_cnt.group(1)) if m_cnt else 0)
    win_count = int(m_cnt.group(1)) if m_cnt else 0
    hidden = (m_hid.group(1).lower() == "true") if m_hid else False

    if procs == 0:
        return {
            "ok": False,
            "windows": 0,
            "hidden": False,
            "error": "未在 System Events 中找到对应的专用浏览器图形进程。(No controllable GUI browser process found.)",
        }
    if win_count == 0:
        return {
            "ok": False,
            "windows": 0,
            "hidden": hidden,
            "error": "专用浏览器进程正在运行，但当前没有可控制的可见窗口（可能仍在启动中或已关闭全部窗口）。(Browser process is running, but no controllable window was found.)",
        }
    return {
        "ok": True,
        "windows": win_count,
        "hidden": hidden,
        "error": "",
    }


@app.post("/api/browser/visibility")
async def api_browser_visibility(request: Request) -> JSONResponse:
    """Hide or show the dedicated Gemini Engine browser window (Win32 on Windows, AppleScript on macOS)."""
    body = await _read_optional_json(request)
    action = str(body.get("action") or "toggle").lower()
    if action not in {"hide", "show", "toggle"}:
        raise HTTPException(status_code=400, detail="action must be hide, show, or toggle")

    profile_id = state.active_profile_id()
    configured_root = str((state.config.get("profiles") or {}).get("root_dir") or "").strip()
    profiles_base = Path(configured_root) if configured_root else PROFILES_DIR
    profile_dir = str((profiles_base / profile_id).resolve())

    from bridge import wsl_proc

    if sys.platform == "darwin":
        return JSONResponse(await asyncio.to_thread(_control_macos_browser_visibility, profile_dir, action))

    running_in_wsl = wsl_proc.is_wsl()
    if os.name != "nt" and not running_in_wsl:
        return JSONResponse({"ok": False, "windows": 0, "hidden": False, "error": "Window visibility control is supported on Windows, WSL, and macOS only."})

    ps_exe = "powershell"
    if running_in_wsl:
        ps_found = wsl_proc.find_powershell_exe()
        if not ps_found:
            return JSONResponse({
                "ok": False,
                "windows": 0,
                "hidden": False,
                "error": "未找到 Windows powershell.exe（请确认 WSL 已启用 Windows Interop）。(Windows powershell.exe not found; ensure WSL interop is enabled.)",
            })
        ps_exe = ps_found
        profile_dir = wsl_proc.resolve_wsl_windows_profile_dir(PROJECT_ROOT, profile_id, configured_root)
        # Fast path: use resident pre-compiled PowerShell WinVis worker (~15ms vs ~2,500ms cold start)
        worker = wsl_proc.get_win_worker()
        if not os.environ.get("PYTEST_CURRENT_TEST") or worker.is_running():
            wresp = await asyncio.to_thread(
                worker.request,
                {"op": "visibility", "profile_dir": profile_dir, "action": action},
            )
            if wresp is not None:
                if wresp.get("ok"):
                    state.browser_windows_visible = not bool(wresp.get("hidden"))
                return JSONResponse({
                    "ok": bool(wresp.get("ok")),
                    "windows": int(wresp.get("windows") or 0),
                    "hidden": bool(wresp.get("hidden")),
                    "error": str(wresp.get("error") or ""),
                })

    # Find top-level windows belonging to msedge/chrome processes launched with this profile dir
    ps_code = f"""
$ErrorActionPreference = 'SilentlyContinue'
Add-Type @"
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;
public class WinVis {{
    public delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);
    [DllImport("user32.dll")] public static extern bool EnumWindows(EnumWindowsProc lpEnumFunc, IntPtr lParam);
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);
    [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
    [DllImport("user32.dll")] public static extern bool SetWindowPos(IntPtr hWnd, IntPtr hWndInsertAfter, int X, int Y, int cx, int cy, uint uFlags);
    [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr hWnd, out RECT lpRect);
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] public static extern bool AttachThreadInput(uint idAttach, uint idAttachTo, bool fAttach);
    [DllImport("user32.dll")] public static extern bool BringWindowToTop(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern bool AllowSetForegroundWindow(int dwProcessId);
    [DllImport("user32.dll")] public static extern bool IsWindow(IntPtr hWnd);
    [DllImport("kernel32.dll")] public static extern uint GetCurrentThreadId();
    [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern bool IsIconic(IntPtr hWnd);
    [DllImport("user32.dll", SetLastError=true)] public static extern bool SystemParametersInfo(uint uiAction, uint uiParam, out RECT pvParam, uint fWinIni);
    [DllImport("user32.dll", EntryPoint="GetWindowLongPtr")] public static extern IntPtr GetWindowLongPtr64(IntPtr hWnd, int nIndex);
    [DllImport("user32.dll", EntryPoint="SetWindowLongPtr")] public static extern IntPtr SetWindowLongPtr64(IntPtr hWnd, int nIndex, IntPtr dwNewLong);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetWindowTextLength(IntPtr hWnd);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetWindowText(IntPtr hWnd, StringBuilder lpString, int nMaxCount);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetClassName(IntPtr hWnd, StringBuilder lpClassName, int nMaxCount);
    [DllImport("user32.dll")] public static extern IntPtr GetWindow(IntPtr hWnd, uint uCmd);
    public struct RECT {{ public int Left; public int Top; public int Right; public int Bottom; }}
    public static void SetTaskbarVisible(IntPtr hWnd, bool showOnTaskbar) {{
        const int GWL_EXSTYLE = -20;
        const long WS_EX_TOOLWINDOW = 0x00000080L;
        const long WS_EX_APPWINDOW = 0x00040000L;
        long ex = GetWindowLongPtr64(hWnd, GWL_EXSTYLE).ToInt64();
        if (showOnTaskbar) {{
            ex = (ex & ~WS_EX_TOOLWINDOW) | WS_EX_APPWINDOW;
        }} else {{
            ex = (ex & ~WS_EX_APPWINDOW) | WS_EX_TOOLWINDOW;
        }}
        ShowWindow(hWnd, 0);
        SetWindowLongPtr64(hWnd, GWL_EXSTYLE, new IntPtr(ex));
        ShowWindow(hWnd, showOnTaskbar ? 9 : 4);
    }}
    public static bool RestoreFocus(long hwndVal) {{
        if (hwndVal <= 0) return false;
        IntPtr target = new IntPtr(hwndVal);
        if (!IsWindow(target)) return false;
        IntPtr curFg = GetForegroundWindow();
        if (curFg == target) return true;
        uint curPid;
        uint fgTid = (curFg != IntPtr.Zero) ? GetWindowThreadProcessId(curFg, out curPid) : 0;
        uint targetPid;
        uint targetTid = GetWindowThreadProcessId(target, out targetPid);
        uint myTid = GetCurrentThreadId();
        bool attachedFg = false;
        bool attachedTarget = false;
        try {{
            if (fgTid != 0 && fgTid != myTid) attachedFg = AttachThreadInput(myTid, fgTid, true);
            if (targetTid != 0 && targetTid != myTid) attachedTarget = AttachThreadInput(myTid, targetTid, true);
            AllowSetForegroundWindow(-1);
            BringWindowToTop(target);
            SetForegroundWindow(target);
        }} finally {{
            if (attachedTarget) AttachThreadInput(myTid, targetTid, false);
            if (attachedFg) AttachThreadInput(myTid, fgTid, false);
        }}
        return GetForegroundWindow() == target;
    }}
    public static void ShowOnMonitor(IntPtr hWnd) {{
        SetTaskbarVisible(hWnd, true);
        RECT cur;
        GetWindowRect(hWnd, out cur);
        RECT work;
        int x = 120, y = 60, w = 1280, h = 900;
        if (SystemParametersInfo(0x0030, 0, out work, 0) && work.Right > work.Left && work.Bottom > work.Top) {{
            int workW = work.Right - work.Left;
            int workH = work.Bottom - work.Top;
            int curW = cur.Right - cur.Left;
            int curH = cur.Bottom - cur.Top;
            int maxW = (workW > 40) ? (workW - 40) : workW;
            int maxH = (workH > 40) ? (workH - 40) : workH;
            w = (curW >= 640 && curW <= workW) ? curW : Math.Min(1280, (workW >= 640) ? Math.Max(640, maxW) : workW);
            h = (curH >= 480 && curH <= workH) ? curH : Math.Min(900, (workH >= 480) ? Math.Max(480, maxH) : workH);
            int xOff = Math.Max(0, Math.Min(120, (workW - w) / 2));
            int yOff = Math.Max(0, Math.Min(60, (workH - h) / 2));
            x = work.Left + xOff;
            y = work.Top + yOff;
        }}
        SetWindowPos(hWnd, IntPtr.Zero, x, y, w, h, 0x0060);
        if (!RestoreFocus(hWnd.ToInt64())) {{
            SetWindowPos(hWnd, new IntPtr(-1), 0, 0, 0, 0, 0x0043);
            SetWindowPos(hWnd, new IntPtr(-2), 0, 0, 0, 0, 0x0043);
            RestoreFocus(hWnd.ToInt64());
        }}
    }}
    public static List<IntPtr> FindForPids(HashSet<uint> pids) {{
        var res = new List<IntPtr>();
        EnumWindows((hWnd, lp) => {{
            uint pid;
            GetWindowThreadProcessId(hWnd, out pid);
            if (pids.Contains(pid) && GetWindow(hWnd, 4) == IntPtr.Zero && GetWindowTextLength(hWnd) > 0) {{
                var cls = new StringBuilder(128);
                GetClassName(hWnd, cls, cls.Capacity);
                if (!string.Equals(cls.ToString(), "Chrome_WidgetWin_1", StringComparison.Ordinal)) {{
                    return true;
                }}
                // Require standard top-level frame style (WS_CAPTION) to exclude borderless IME/helper overlays
                const int GWL_STYLE = -16;
                const long WS_CAPTION = 0x00C00000L;
                if ((GetWindowLongPtr64(hWnd, GWL_STYLE).ToInt64() & WS_CAPTION) != WS_CAPTION) {{
                    return true;
                }}
                var title = new StringBuilder(256);
                GetWindowText(hWnd, title, title.Capacity);
                var titleStr = title.ToString();
                if (titleStr.IndexOf("UIProxy", StringComparison.OrdinalIgnoreCase) >= 0 ||
                    titleStr.IndexOf("Default IME", StringComparison.OrdinalIgnoreCase) >= 0 ||
                    titleStr.IndexOf("MSCTFIME", StringComparison.OrdinalIgnoreCase) >= 0) {{
                    return true;
                }}
                res.Add(hWnd);
            }}
            return true;
        }}, IntPtr.Zero);
        return res;
    }}
}}
"@
$target = '{profile_dir.replace("'", "''")}'
$targetRe = [regex]::Escape($target) + '(?=["\\s]|$)'
$pids = New-Object 'System.Collections.Generic.HashSet[uint32]'
Get-CimInstance Win32_Process -Filter "Name='msedge.exe' OR Name='chrome.exe'" | Where-Object {{
    $_.CommandLine -and ($_.CommandLine -imatch $targetRe) -and $_.CommandLine -notlike '*--type=*'
}} | ForEach-Object {{ [void]$pids.Add([uint32]$_.ProcessId) }}
$wins = [WinVis]::FindForPids($pids)
$act = '{action}'
$shouldHide = ($act -eq 'hide')
if ($act -eq 'toggle') {{
    $anyOnScreen = $false
    foreach ($h in $wins) {{
        $r = New-Object WinVis+RECT
        [void][WinVis]::GetWindowRect($h, [ref]$r)
        # Only treat as off-screen when BOTH X and Y are pushed far negative or either hits extreme off-screen (safe with left-side secondary monitors)
        $isOffScreen = (($r.Left -lt -2000) -and ($r.Top -lt -2000)) -or ($r.Left -le -10000) -or ($r.Top -le -10000)
        if ((-not $isOffScreen) -and (-not [WinVis]::IsIconic($h)) -and [WinVis]::IsWindowVisible($h)) {{
            $anyOnScreen = $true
            break
        }}
    }}
    $shouldHide = $anyOnScreen
}}
$hiddenNow = $false
foreach ($h in $wins) {{
    if ($shouldHide) {{
        # Hide completely from desktop AND Windows Taskbar (WS_EX_TOOLWINDOW) while keeping non-minimized/visible off-screen
        # so Chromium stays 100% unthrottled in the background!
        [WinVis]::SetTaskbarVisible($h, $false)
        [void][WinVis]::SetWindowPos($h, [IntPtr](1), -2400, -2400, 1280, 900, 0x0010)
        $hiddenNow = $true
    }} else {{
        [WinVis]::ShowOnMonitor($h)
        $hiddenNow = $false
    }}
}}
Write-Output ("COUNT=" + $wins.Count + ";HIDDEN=" + $hiddenNow)
"""
    try:
        # Use UTF-16LE Base64 -EncodedCommand so Chinese paths (e.g. 网页端) are 100% encoding-safe on Windows
        encoded = base64.b64encode(ps_code.encode("utf-16-le")).decode("ascii")
        run_kwargs: Dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "timeout": 10,
        }
        if os.name == "nt":
            run_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        elif Path("/mnt/c").is_dir():
            run_kwargs["cwd"] = "/mnt/c"
        proc = await asyncio.to_thread(
            subprocess.run,
            [ps_exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded],
            **run_kwargs,
        )
        out = (proc.stdout or "").strip()
        m_cnt = re.search(r"COUNT=(\d+)", out)
        m_hid = re.search(r"HIDDEN=(True|False)", out, re.IGNORECASE)
        count = int(m_cnt.group(1)) if m_cnt else 0
        hidden = (m_hid.group(1).lower() == "true") if m_hid else False
        if count > 0:
            state.browser_windows_visible = not hidden
        return JSONResponse({"ok": count > 0, "windows": count, "hidden": hidden, "error": "" if count > 0 else "No matching Gemini browser window found."})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)})


_ALLOWED_WSL_WIN_OPS = {
    "ping",
    "find_browser_pids",
    "launch_browser",
    "stop_browsers",
    "open_path",
    "get_foreground_hwnd",
    "restore_focus",
}
_ALLOWED_WSL_BROWSER_EXES = {"msedge.exe", "chrome.exe"}
_ALLOWED_WSL_WINDOW_STYLES = {"Normal", "Minimized", "Maximized", "Hidden"}

# A browser executable may only be launched from its real install location. Checking just the
# file name let any %TEMP%\msedge.exe be started with arbitrary arguments.
_ALLOWED_BROWSER_EXE_DIRS = (
    "program files\\microsoft\\edge\\application",
    "program files (x86)\\microsoft\\edge\\application",
    "program files\\google\\chrome\\application",
    "program files (x86)\\google\\chrome\\application",
)
# Per-user Chrome install: <drive>:\Users\<name>\AppData\Local\Google\Chrome\Application
_ALLOWED_BROWSER_EXE_USER_RE = re.compile(
    r"^users\\[^\\]+\\appdata\\local\\google\\chrome\\application\\[^\\]+\.exe$"
)


def _is_trusted_browser_exe_path(exe: str) -> bool:
    """Return True when `exe` lives in a well-known Edge/Chrome install directory."""
    norm = _norm_win_path(exe).lstrip("\\")
    if not norm or len(norm) < 4 or norm[1] != ":" or norm[2] != "\\":
        return False
    rel = norm[3:]
    # Reject traversal before comparing: "...\Application\..\..\Temp\msedge.exe" is not trusted.
    if ".." in rel.split("\\"):
        return False
    for suffix in _ALLOWED_BROWSER_EXE_DIRS:
        prefix = suffix + "\\"
        if rel.startswith(prefix) and "\\" not in rel[len(prefix):]:
            return True
    return bool(_ALLOWED_BROWSER_EXE_USER_RE.match(rel))


def _norm_win_path(raw: str) -> str:
    cleaned = raw.strip().replace("/", "\\")
    while "\\\\" in cleaned[2:]:
        cleaned = cleaned[:2] + cleaned[2:].replace("\\\\", "\\")
    return cleaned.rstrip("\\").lower()


_USER_DATA_DIR_SWITCHES = ("--user-data-dir", "-user-data-dir", "/user-data-dir")


def _pin_user_data_dir(args: List[str], profile_dir: str) -> List[str]:
    """Keep every non-profile flag, and force exactly one user-data-dir: ``profile_dir``.

    Chromium accepts ``--user-data-dir=PATH``, a following argument, and the Windows
    ``-`` / ``/`` spellings. Checking only the equals form let a caller omit the flag
    (opening the user's own Chrome profile) or point another spelling at a second account.
    """
    kept: List[str] = []
    named: List[str] = []
    index = 0
    while index < len(args):
        token = args[index]
        low = token.lower()
        switch = next((name for name in _USER_DATA_DIR_SWITCHES if low == name or low.startswith(name + "=")), "")
        if not switch:
            kept.append(token)
            index += 1
            continue
        if low.startswith(switch + "="):
            named.append(token.split("=", 1)[1].strip().strip('"'))
            index += 1
            continue
        if index + 1 >= len(args):
            raise HTTPException(status_code=400, detail="--user-data-dir is missing its path.")
        named.append(args[index + 1].strip().strip('"'))
        index += 2
    expected = _norm_win_path(profile_dir)
    for path in named:
        if _norm_win_path(path) != expected:
            raise HTTPException(status_code=400, detail="--user-data-dir must match profile_dir.")
    # Chromium stops reading switches at a bare "--". The pinned directory has to
    # come before that, or the browser opens the user's default profile.
    if "--" in kept:
        cut = kept.index("--")
        return [*kept[:cut], f"--user-data-dir={profile_dir}", *kept[cut:]]
    return [*kept, f"--user-data-dir={profile_dir}"]


def _other_account_pids(wsl_proc_mod: Any, active_dir: str, companion_dir: str, profiles_root: str) -> List[int]:
    """PIDs of account windows that are not the active profile.

    A failed query is not an empty list. Companion is excluded.
    """
    root_pids = wsl_proc_mod.find_wsl_windows_browser_pids(profiles_root=profiles_root)
    own_pids = wsl_proc_mod.find_wsl_windows_browser_pids(profile_dir=active_dir)
    companion_pids = wsl_proc_mod.find_wsl_windows_browser_pids(profile_dir=companion_dir)
    if root_pids is None or own_pids is None or companion_pids is None:
        raise HTTPException(
            status_code=503,
            detail="Could not query Windows browser processes. Refusing to launch.",
        )
    companion_set = set(companion_pids)
    accounts = [pid for pid in root_pids if pid not in companion_set]
    own_set = set(own_pids)
    return [pid for pid in sorted(set(accounts) | own_set) if pid not in own_set]


def _is_win_subpath(child: str, parent: str) -> bool:
    if not child or not parent:
        return False
    parts = [p for p in child.replace("/", "\\").split("\\") if p]
    if ".." in parts:
        return False
    c_norm = _norm_win_path(child)
    p_norm = _norm_win_path(parent)
    if not c_norm or not p_norm:
        return False
    return c_norm == p_norm or c_norm.startswith(p_norm + "\\")


def _validate_wsl_win_op(body: Dict[str, Any], wsl_proc_mod: Any) -> Dict[str, Any]:
    op = str(body.get("op") or "").strip()
    if op not in _ALLOWED_WSL_WIN_OPS:
        raise HTTPException(status_code=400, detail=f"Unsupported op: {op}")

    configured_root = str((state.config.get("profiles") or {}).get("root_dir") or "").strip()

    if op == "ping":
        return {"op": "ping"}

    if op == "get_foreground_hwnd":
        return {"op": "get_foreground_hwnd"}

    if op == "restore_focus":
        try:
            hwnd_val = int(body.get("hwnd") or 0)
        except Exception:
            raise HTTPException(status_code=400, detail="restore_focus requires an integer hwnd.")
        if hwnd_val <= 0:
            raise HTTPException(status_code=400, detail="restore_focus requires a positive hwnd.")
        return {"op": "restore_focus", "hwnd": hwnd_val}

    if op == "find_browser_pids":
        return {
            "op": "find_browser_pids",
            "profile_dir": str(body.get("profile_dir") or "").strip(),
            "profiles_root": str(body.get("profiles_root") or "").strip(),
        }

    if op == "launch_browser":
        exe = str(body.get("exe") or "").strip()
        if not exe or not wsl_proc_mod.is_windows_drive_path(exe):
            raise HTTPException(status_code=400, detail="launch_browser requires a valid Windows drive executable path.")
        exe_name = exe.replace("/", "\\").rsplit("\\", 1)[-1].lower()
        if exe_name not in _ALLOWED_WSL_BROWSER_EXES:
            raise HTTPException(status_code=400, detail=f"Disallowed browser executable: {exe_name}")
        if not _is_trusted_browser_exe_path(exe):
            raise HTTPException(
                status_code=400,
                detail="Browser executable must live in a trusted Edge/Chrome install directory.",
            )
        win_style = str(body.get("window_style") or "Normal").strip() or "Normal"
        if win_style not in _ALLOWED_WSL_WINDOW_STYLES:
            raise HTTPException(status_code=400, detail=f"Invalid window_style: {win_style}")
        pdir = str(body.get("profile_dir") or "").strip()
        expected_root = wsl_proc_mod.resolve_wsl_windows_profiles_root(PROJECT_ROOT, configured_root)
        if not pdir or not _is_win_subpath(pdir, expected_root):
            raise HTTPException(status_code=400, detail="profile_dir must stay within the configured profiles root.")
        from bridge.single_account import COMPANION_PROFILE_ID

        active_dir = wsl_proc_mod.resolve_wsl_windows_profile_dir(
            PROJECT_ROOT, state.active_profile_id(), configured_root
        )
        companion_dir = wsl_proc_mod.resolve_wsl_windows_profile_dir(
            PROJECT_ROOT, COMPANION_PROFILE_ID, configured_root
        )
        allowed = {_norm_win_path(active_dir), _norm_win_path(companion_dir)}
        if _norm_win_path(pdir) not in allowed:
            raise HTTPException(
                status_code=403,
                detail="launch_browser may only open the single active account or the Companion window.",
            )
        raw_args = body.get("args")
        if raw_args is None:
            supplied_args: List[str] = []
        elif isinstance(raw_args, list) and all(isinstance(a, str) for a in raw_args):
            supplied_args = list(raw_args)
        else:
            raise HTTPException(status_code=400, detail="args must be a list of strings.")
        # Validate Chromium flags against a strict allowlist to block command-executing flags
        # such as --gpu-launcher, --renderer-cmd-prefix, --utility-cmd-prefix, --remote-debugging-port.
        _SAFE_CHROMIUM_FLAGS = {
            "user-data-dir",
            "load-extension",
            "no-first-run",
            "no-default-browser-check",
            "disable-fre",
            "disable-background-timer-throttling",
            "disable-backgrounding-occluded-windows",
            "disable-renderer-backgrounding",
            "disable-features",
            "window-size",
            "window-position",
            "app",
            "new-window",
            "start-minimized",
            "start-maximized",
            "profile-directory",
        }
        after_end_of_opts = False
        for a in supplied_args:
            s = a.strip()
            if after_end_of_opts:
                continue
            if s == "--":
                after_end_of_opts = True
                continue
            if s.startswith("-") or s.startswith("/"):
                flag_body = s.lstrip("-/").split("=", 1)[0].lower()
                if flag_body not in _SAFE_CHROMIUM_FLAGS:
                    raise HTTPException(status_code=400, detail=f"Disallowed browser argument: {flag_body}")
        # Omitted args used to skip the pin and open the user's default Chrome profile.
        args_list = _pin_user_data_dir(supplied_args, pdir)
        if _norm_win_path(pdir) == _norm_win_path(active_dir):
            other = _other_account_pids(wsl_proc_mod, active_dir, companion_dir, expected_root)
            if other:
                raise HTTPException(
                    status_code=409,
                    detail="Another account's browser is already running. Close that window first.",
                )
        return {
            "op": "launch_browser",
            "exe": exe,
            "profile_dir": pdir,
            "args": args_list,
            "window_style": win_style,
        }

    if op == "stop_browsers":
        proot = str(body.get("profiles_root") or "").strip()
        expected_root = wsl_proc_mod.resolve_wsl_windows_profiles_root(PROJECT_ROOT, configured_root)
        if not proot or _norm_win_path(proot) != _norm_win_path(expected_root):
            raise HTTPException(status_code=400, detail="profiles_root must match this project's profiles root.")
        return {"op": "stop_browsers", "profiles_root": proot}

    if op == "open_path":
        target = str(body.get("path") or "").strip()
        if not target:
            raise HTTPException(status_code=400, detail="Missing path.")
        host = str(state.config.get("host") or "127.0.0.1")
        port = int(state.config.get("port") or 18765)
        allowed_urls = {
            f"http://{host}:{port}",
            f"http://127.0.0.1:{port}",
            f"http://localhost:{port}",
        }
        if target.rstrip("/") in allowed_urls:
            return {"op": "open_path", "path": target}
        media_win_root = wsl_proc_mod.wsl_to_windows_path(MEDIA_DIR)
        if media_win_root and _is_win_subpath(target, media_win_root):
            # Same inert-type whitelist as POST /api/media/open: never hand a script or
            # executable payload from MEDIA_DIR to the Windows default handler.
            if Path(target.replace("\\", "/")).suffix.lower() not in OPENABLE_MEDIA_EXTS:
                raise HTTPException(status_code=400, detail="File type is not openable.")
            return {"op": "open_path", "path": target}
        raise HTTPException(status_code=400, detail="open_path is restricted to the local Companion URL or bridge media files.")

    raise HTTPException(status_code=400, detail=f"Unsupported op: {op}")


@app.post("/api/wsl/win-op")
async def api_wsl_win_op(request: Request) -> JSONResponse:
    """Fast local RPC bridge to the resident Windows PowerShell worker on WSL (~10ms)."""
    from bridge import wsl_proc

    verify_api_auth(request)
    if not wsl_proc.is_wsl():
        raise HTTPException(status_code=400, detail="Only available on WSL.")
    body = await _read_optional_json(request)
    validated = _validate_wsl_win_op(body, wsl_proc)
    resp = await asyncio.to_thread(wsl_proc.get_win_worker().request, validated)
    if resp is None:
        return JSONResponse({"ok": False, "error": "Resident Windows worker unavailable."})
    return JSONResponse(resp)


@app.get("/api/slots")
async def api_list_slots(request: Request) -> JSONResponse:
    verify_api_auth(request)
    state.slot_pool.sync_primary_refs(state.turn_lock, state.session)
    return JSONResponse({"ok": True, **state.slot_pool.snapshot()})


@app.post("/api/slots/restore")
async def api_restore_slot_session(request: Request) -> JSONResponse:
    """Restore a saved CLI session's Gemini Web conversation binding (primary or lazy secondary)."""
    verify_api_auth(request)
    state.slot_pool.sync_primary_refs(state.turn_lock, state.session)
    body = await _read_optional_json(request)
    skey = normalize_session_key(body.get("session_key"))
    conv_id = str(body.get("conversation_id") or "").strip()
    conv_url = str(body.get("conversation_url") or "").strip()
    if conv_url and not conv_url.startswith("https://gemini.google.com/"):
        conv_url = ""
    if not conv_url and conv_id and re.fullmatch(r"[a-zA-Z0-9_-]{6,64}", conv_id):
        conv_url = f"https://gemini.google.com/app/{conv_id}"
    conv_title = str(body.get("conversation_title") or "").strip()[:120]
    try:
        turn_count = max(0, int(body.get("turn_count") or 0))
    except Exception:
        turn_count = 0

    if not skey:
        ext = state.get_active_extension()
        if ext is None or not (conv_id or conv_url):
            return JSONResponse({"ok": True, "restored": False, "slot_id": "slot_0"})
        if state.turn_lock.locked():
            return JSONResponse({"ok": True, "restored": False, "slot_id": "slot_0", "reason": "busy"})
        if conv_id and ext.conversation_id == conv_id:
            return JSONResponse({"ok": True, "restored": True, "slot_id": "slot_0", "already_open": True})
        try:
            # Opening a conversation replaces the live tab, so serialize it against a turn that
            # may start right after the `locked()` probe above.
            restored_ok = False
            async with state.turn_lock:
                if conv_id and ext.conversation_id == conv_id:
                    return JSONResponse({"ok": True, "restored": True, "slot_id": "slot_0", "already_open": True})
                resp = await state.send_ext_request(
                    ext,
                    {"type": "OPEN_CONVERSATION", "target": conv_id or conv_url},
                    timeout_s=20.0,
                )
                if resp.get("ok"):
                    item = resp.get("item") or {}
                    _update_extension_conversation_meta(
                        ext,
                        url=str(item.get("url") or conv_url or "") or None,
                        conversation_id=str(item.get("id") or conv_id or "") or None,
                        conversation_title=str(item.get("title") or conv_title or "") or None,
                        is_new_chat=False,
                        prefer_provided_title=True,
                    )
                    user_turn_count = int(resp.get("userTurnCount") or turn_count or 0)
                    if user_turn_count > 0:
                        state.session.turn_count = user_turn_count
                    restored_ok = True
            if restored_ok:
                await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})
                return JSONResponse({"ok": True, "restored": True, "slot_id": "slot_0"})
        except Exception as exc:
            logger.debug("Primary slot conversation restore skipped: %s", exc)
        return JSONResponse({"ok": True, "restored": False, "slot_id": "slot_0"})

    slot = state.slot_pool.restore_session_binding(
        session_key=skey,
        conversation_id=conv_id,
        conversation_url=conv_url,
        conversation_title=conv_title,
        turn_count=turn_count,
    )
    if slot is None:
        return JSONResponse({"ok": True, "restored": False, "reason": "pool_full"})
    await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})
    return JSONResponse({"ok": True, "restored": True, "slot_id": slot.slot_id, "lazy": True})


@app.post("/api/slots/{slot_id}/close")
async def api_close_slot(slot_id: str, request: Request) -> JSONResponse:
    verify_api_auth(request)
    slot = state.slot_pool.get_slot(slot_id)
    if slot is None:
        return JSONResponse({"ok": False, "error": f"Unknown slot: {slot_id}"}, status_code=404)
    if slot.is_primary:
        return JSONResponse({"ok": False, "error": "Cannot close primary slot_0."}, status_code=400)
    # Claim the slot lock before touching the window: a plain `slot.busy` check would let a new
    # turn grab the slot between the check and CLOSE_SLOT_WINDOW, killing its fresh window.
    if not state.slot_pool.try_claim_for_reap(slot):
        return JSONResponse({"ok": False, "error": f"Slot {slot_id} is currently busy."}, status_code=409)
    try:
        ext = state.get_active_extension()
        if ext is not None and (slot.window_id or slot.tab_id):
            try:
                await state.send_ext_request(
                    ext,
                    {
                        "type": "CLOSE_SLOT_WINDOW",
                        "slotId": slot.slot_id,
                        "windowId": slot.window_id,
                        "tabId": slot.tab_id,
                    },
                    timeout_s=10.0,
                )
            except Exception:
                pass
        state.slot_pool.release_secondary_slot(slot_id, claimed=True)
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("Close slot %s failed: %s", slot_id, exc)
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    finally:
        if slot_id in state.slot_pool.slots:
            state.slot_pool.finish_reap_claim(slot)
    await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})
    return JSONResponse({"ok": True, "closed": slot_id, "slots": state.slot_pool.snapshot()})


@app.post("/api/turn/stop")
async def api_stop_turn(request: Request) -> JSONResponse:
    """Force-abort an active Gemini Web generation (scoped to target slot, or slot_0 by default)."""
    ext = state.get_active_extension()
    body = await _read_optional_json(request)
    stop_all = bool(body.get("all"))
    req_slot_id = str(body.get("slot_id") or "").strip()
    req_session = normalize_session_key(body.get("session_key") or _extract_request_session_key(request))

    explicit_target = bool(req_slot_id or req_session)
    target_slot: Optional[SlotState] = None
    if not stop_all:
        if req_slot_id:
            target_slot = state.slot_pool.get_slot(req_slot_id)
        elif req_session:
            target_slot = state.slot_pool.find_by_session_key(req_session)
        else:
            # Default unscoped /api/turn/stop targets primary slot_0 so stopping the
            # interactive CLI never aborts concurrent --session background subagents.
            target_slot = state.slot_pool.primary

    if stop_all:
        for tid, q in list(state.active_turn_queues.items()):
            with suppress(Exception):
                await q.put({"type": "TURN_ERROR", "turnId": tid, "code": "interrupted", "error": "Interrupted by user"})
    elif target_slot is not None:
        target_tid = (target_slot.active_turn or {}).get("turn_id")
        if not target_tid and target_slot.is_primary:
            target_tid = (state.active_turn or {}).get("turn_id")
        if target_tid and target_tid in state.active_turn_queues:
            with suppress(Exception):
                await state.active_turn_queues[target_tid].put(
                    {"type": "TURN_ERROR", "turnId": target_tid, "code": "interrupted", "error": "Interrupted by user"}
                )

    clicked = False
    if ext is not None and (stop_all or target_slot is not None):
        # `{"all": true}` must stop *every* browser tab too. Sending a single unscoped
        # STOP_TURN only aborts slot_0 and leaves background slots generating forever, even
        # though their server-side queues were already terminated.
        stop_targets: List[Optional[SlotState]] = (
            list(state.slot_pool.slots.values()) if stop_all else [target_slot]
        )
        for stop_target in stop_targets:
            if stop_target is not None and not stop_target.is_primary and not stop_target.tab_id:
                continue
            stop_payload: Dict[str, Any] = {"type": "STOP_TURN"}
            if stop_target is not None and not stop_target.is_primary and stop_target.tab_id:
                stop_payload["tabId"] = stop_target.tab_id
                stop_payload["slotId"] = stop_target.slot_id
            try:
                resp = await state.send_ext_request(ext, stop_payload, timeout_s=5.0)
                clicked = clicked or bool(resp.get("clickedStop"))
            except Exception:
                pass

    if stop_all:
        out_slot_id = "all"
    elif target_slot is not None:
        out_slot_id = target_slot.slot_id
    elif explicit_target:
        out_slot_id = req_slot_id or req_session
    else:
        out_slot_id = "slot_0"
    return JSONResponse({"ok": True, "clicked_stop": clicked, "slot_id": out_slot_id})


@app.post("/api/debug/dom")
async def api_debug_dom(request: Request) -> JSONResponse:
    ext = state.get_active_extension()
    if not ext:
        raise HTTPException(status_code=503, detail="Extension not connected.")
    body = await _read_optional_json(request)
    resp = await state.send_ext_request(ext, {"type": "INSPECT_DOM", "action": body.get("action", "summary")}, timeout_s=15.0)
    return JSONResponse(resp)


@app.post("/api/usage/refresh")
async def api_refresh_usage() -> JSONResponse:
    ext = state.get_active_extension()
    if not ext:
        raise HTTPException(status_code=503, detail="Extension not connected.")
    resp = await state.send_ext_request(ext, {"type": "FETCH_OFFICIAL_USAGE"}, timeout_s=35.0)
    return JSONResponse({"ok": True, "official_usage": resp, "state": state.snapshot()})


@app.post("/api/session/new")
async def api_new_chat() -> JSONResponse:
    if not state.get_active_extension():
        raise HTTPException(status_code=503, detail="Extension not connected.")
    async with state.turn_lock:
        ext = state.get_active_extension()
        if not ext:
            raise HTTPException(status_code=503, detail="Extension not connected.")
        resp = await state.send_ext_request(ext, {"type": "NEW_CHAT"}, timeout_s=20.0)
        if resp.get("ok"):
            _reset_extension_to_new_chat(ext, str(resp.get("url") or ""))
            state.session.reset()
            state.session.pending_handoff_brief = ""
            # 在同一把 turn_lock 内恢复默认 Chat/Task 模式，避免与新到达的提问并发竞态
            await apply_default_mode_to_new_chat(ext)
    snap = state.snapshot()
    await state.broadcast_companion({"type": "STATE", "state": snap})
    return JSONResponse({"ok": bool(resp.get("ok")), "state": snap})


@app.post("/api/session/handoff")
async def api_handoff() -> JSONResponse:
    ext = state.get_active_extension()
    if not ext:
        raise HTTPException(status_code=503, detail="Extension not connected.")
    if state.turn_lock.locked():
        raise HTTPException(status_code=429, detail="Busy generating another turn.")
    async with state.turn_lock:
        ok, summary_or_err, handoff_path = await perform_handoff(ext, state.slot_pool.primary)
    return JSONResponse(
        {
            "ok": ok,
            "summary": summary_or_err if ok else "",
            "error": "" if ok else summary_or_err,
            "handoff_path": handoff_path,
            "state": state.snapshot(),
        }
    )


@app.get("/api/media")
async def api_list_media(request: Request) -> JSONResponse:
    enforce_read_api_auth(request, state.token, state.config)
    return JSONResponse({"items": state.media_store.list_media()})


@app.get("/api/progress")
@app.get("/api/live")
async def api_conversation_progress(
    request: Request,
    target: str = "",
    full: bool = False,
    exact: bool = False,
    include_turns: bool = False,
    open_if_closed: bool = True,
    session: str = "",
) -> JSONResponse:
    enforce_read_api_auth(request, state.token, state.config)
    req_session = (session or request.headers.get("x-bridge-session") or "").strip()
    report = await query_conversation_progress(
        target=target,
        full=full,
        exact=exact,
        include_turns=include_turns,
        open_if_closed=open_if_closed,
        session_key=req_session,
    )
    return JSONResponse(report)


@app.get("/api/files/remote")
async def api_list_remote_files(request: Request, session: str = "") -> JSONResponse:
    enforce_read_api_auth(request, state.token, state.config)
    ext = state.get_active_extension()
    if not ext:
        raise HTTPException(status_code=503, detail="Extension not connected.")
    req_session = normalize_session_key(session or _extract_request_session_key(request))
    target_slot = state.slot_pool.find_by_session_key(req_session) if req_session else None
    list_payload = _attach_slot_target({"type": "LIST_GENERATED_FILES"}, target_slot)
    resp = await state.send_ext_request(ext, list_payload, timeout_s=20.0)
    return JSONResponse(
        {
            "ok": bool(resp.get("ok", True)),
            "files": resp.get("files") or [],
            "error": resp.get("error") or "",
        }
    )


@app.post("/api/files/download")
async def api_download_remote_files(request: Request) -> JSONResponse:
    ext = state.get_active_extension()
    if not ext:
        raise HTTPException(status_code=503, detail="Extension not connected.")
    body = await _read_optional_json(request)
    selector = body.get("selector")
    if not isinstance(selector, dict):
        target = str(body.get("target") or "latest").strip()
        op, parsed_sel = _parse_download_selector(target)
        selector = {"mode": "latest"} if op == "list" else parsed_sel
    req_session = normalize_session_key(body.get("session_key") or _extract_request_session_key(request))
    target_slot = state.slot_pool.find_by_session_key(req_session) if req_session else None
    dl_payload = _attach_slot_target(
        {"type": "DOWNLOAD_GENERATED_FILES", "selector": selector},
        target_slot,
    )
    async with state.download_lock:
        resp = await state.send_ext_request(
            ext,
            dl_payload,
            timeout_s=90.0,
        )
    saved_recs = await _save_extension_files(resp.get("files") or [])
    errors = [str(e) for e in (resp.get("errors") or []) if e]
    if saved_recs:
        await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})
    return JSONResponse(
        {
            "ok": len(saved_recs) > 0,
            "files": saved_recs,
            "matched_count": int(resp.get("matchedCount") or len(saved_recs)),
            "errors": errors,
            "error": "" if saved_recs else str(resp.get("error") or (errors[0] if errors else "No matching generated files found.")),
            "state": state.snapshot(),
        }
    )


@app.post("/api/media/upload")
async def api_upload_media(
    file: UploadFile = File(...),
    inject: bool = Form(True),
) -> JSONResponse:
    raw = await file.read(MAX_ATTACH_BYTES + 1)
    if not raw:
        raise HTTPException(status_code=400, detail="Empty upload.")
    if len(raw) > MAX_ATTACH_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"Upload exceeds {MAX_ATTACH_BYTES // (1024 * 1024)} MB limit.",
        )
    mime = file.content_type or "image/png"
    original_name = file.filename or "upload"
    rec = state.media_store.save_bytes(
        raw, mime_type=mime, source="upload", alt=original_name,
        original_filename=original_name,
    )
    await state.broadcast_companion({"type": "MEDIA_ADDED", "item": rec})

    # Images use @img:; any other document/archive uses @attach: (same upload pipe).
    is_image = mime.lower().startswith("image/") or Path(rec["filename"]).suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".gif"}
    kind = "image" if is_image else "attachment"

    injected = False
    inject_error = ""
    if inject:
        ext = state.get_active_extension()
        if ext:
            try:
                resp = await state.send_ext_request(
                    ext,
                    {
                        "type": "UPLOAD_ONLY",
                        "images": [
                            {
                                "mimeType": mime,
                                "dataBase64": base64.b64encode(raw).decode("ascii"),
                                # Attach under the user's real filename, not the
                                # internal `up_<ts>_NN` disk name. Gemini shows
                                # this in the composer chip and refers to it in
                                # its reply; an opaque internal name makes the
                                # model report that the upload never arrived.
                                "filename": original_name,
                                "kind": kind,
                            }
                        ],
                    },
                    timeout_s=25.0,
                )
                injected = bool(resp.get("ok"))
                inject_error = str(resp.get("error") or "")
            except Exception as exc:
                inject_error = str(exc)
        else:
            inject_error = "Extension not connected."

    path_str = rec["path"]
    cmd = "@img" if is_image else "@attach"
    directive = f'{cmd}:"{path_str}"' if " " in path_str else f"{cmd}:{path_str}"
    return JSONResponse(
        {
            "ok": True,
            "item": rec,
            "injected": injected,
            "inject_error": inject_error,
            "img_directive": directive,  # backward-compatible key name
            "directive": directive,
            "kind": kind,
        }
    )


def open_local_path(path: Path) -> Tuple[bool, str]:
    """Cross-platform helper to open a local file with the OS default application."""
    try:
        if sys.platform == "darwin":
            subprocess.Popen(
                ["open", str(path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True, ""
        if os.name == "nt" or hasattr(os, "startfile"):
            os.startfile(str(path))  # type: ignore[attr-defined]
            return True, ""
        if sys.platform.startswith("linux"):
            from bridge import wsl_proc
            if wsl_proc.is_wsl():
                win_path = wsl_proc.wsl_to_windows_path(path)
                if win_path and wsl_proc.get_win_worker().is_running():
                    wresp = wsl_proc.get_win_worker().request({"op": "open_path", "path": win_path})
                    if wresp and wresp.get("ok"):
                        return True, ""
                if win_path:
                    popen_kw: Dict[str, Any] = {
                        "stdout": subprocess.DEVNULL,
                        "stderr": subprocess.DEVNULL,
                    }
                    if Path("/mnt/c").is_dir():
                        popen_kw["cwd"] = "/mnt/c"
                    # 优先使用 PowerShell -EncodedCommand + 单引号转义，彻底规避 cmd.exe /c start 元字符注入
                    ps_exe = wsl_proc.find_powershell_exe()
                    if ps_exe:
                        ps_cmd = "Start-Process -FilePath $env:GWB_OPEN_TARGET"
                        encoded = base64.b64encode(ps_cmd.encode("utf-16-le")).decode("ascii")
                        ps_env = dict(os.environ)
                        ps_env["GWB_OPEN_TARGET"] = win_path
                        ps_popen_kw = dict(popen_kw)
                        ps_popen_kw["env"] = ps_env
                        subprocess.Popen(
                            [ps_exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded],
                            **ps_popen_kw,
                        )
                        return True, ""
                    cmd_exe = wsl_proc.find_cmd_exe()
                    if cmd_exe and not any(ch in win_path for ch in '&|^%!"<>\r\n'):
                        subprocess.Popen([cmd_exe, "/c", "start", "", win_path], **popen_kw)
                        return True, ""
            subprocess.Popen(
                ["xdg-open", str(path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True, ""
        return False, f"Unsupported platform for opening local files: {sys.platform}"
    except Exception as exc:
        return False, str(exc)


@app.post("/api/chat/send")
async def api_chat_send(request: Request) -> JSONResponse:
    """Send a prompt to Gemini Web together with locally stored attachments.

    The Companion UI could only *stage* files in the composer (`UPLOAD_ONLY`),
    which never submits them: the chips piled up unread and Gemini kept
    answering that it could not see the upload. This endpoint closes the loop
    by running a real turn through `execute_web_turn`, the same path the CLI and
    the OpenAI-compatible API already use.

    Body: {"text": str, "attachments": [<media filename>...], "newChat": bool}
    """
    body = await _read_optional_json(request)
    text = str(body.get("text") or "").strip()
    raw_attachments = body.get("attachments") or []
    new_chat = bool(body.get("newChat"))

    if not isinstance(raw_attachments, list):
        raise HTTPException(status_code=400, detail="attachments must be a list of media filenames.")
    # A prompt with neither text nor attachments would just burn an empty turn.
    if not text and not raw_attachments:
        raise HTTPException(status_code=400, detail="Provide text and/or at least one attachment.")
    # Validate the request before touching the extension: a malformed request
    # should not report "extension not connected", which hides the real problem.
    ext = state.get_active_extension()
    if not ext:
        raise HTTPException(status_code=503, detail="Extension not connected.")
    if len(raw_attachments) > MAX_ATTACHMENTS_PER_TURN:
        raise HTTPException(
            status_code=400,
            detail=f"Too many attachments (max {MAX_ATTACHMENTS_PER_TURN}).",
        )

    images: List[Dict[str, Any]] = []
    used: List[str] = []
    errors: List[str] = []
    total_attach_bytes = 0
    max_total_attach_bytes = 64 * 1024 * 1024
    for name in raw_attachments:
        filename = str(name or "")
        target = state.media_store.resolve_safe_path(filename)
        if not target:
            # resolve_safe_path already rejects traversal, `_index.json` and
            # non-regular files, so this is a safe blanket refusal.
            errors.append(f"Attachment not found: {filename}")
            continue
        try:
            size = target.stat().st_size
            if size > MAX_ATTACH_BYTES:
                errors.append(
                    f"Attachment too large ({size / 1024 / 1024:.1f} MB > "
                    f"{MAX_ATTACH_BYTES // (1024 * 1024)} MB): {filename}"
                )
                continue
            if total_attach_bytes + size > max_total_attach_bytes:
                errors.append(
                    f"Total attachment payload exceeds {max_total_attach_bytes // (1024 * 1024)} MB limit: {filename}"
                )
                continue
            raw_bytes = target.read_bytes()
            total_attach_bytes += len(raw_bytes)
        except OSError as exc:
            errors.append(f"Failed to read {filename}: {exc}")
            continue

        # Recover the user's original name: media_store rewrites uploads to
        # `up_<ts>_NN.<ext>` on disk, and Gemini shows (and reasons about) the
        # filename we hand it. Sending the internal name made the model report
        # that the expected archive never arrived.
        record = next(
            (it for it in (state.media_store.list_media(limit=500) or []) if it.get("filename") == filename),
            None,
        )
        display_name = str((record or {}).get("alt") or filename)

        suffix = target.suffix.lower()
        is_image = suffix in {".png", ".jpg", ".jpeg", ".webp", ".gif"}
        mime_type = (record or {}).get("mime_type") or mimetypes.guess_type(str(target))[0] or ""
        if not mime_type:
            mime_type = f"image/{suffix.lstrip('.')}" if is_image else "application/octet-stream"
        if mime_type == "image/jpg":
            mime_type = "image/jpeg"

        images.append(
            {
                "mimeType": mime_type,
                "dataBase64": base64.b64encode(raw_bytes).decode("ascii"),
                "filename": display_name,
                "kind": "image" if is_image else "attachment",
            }
        )
        used.append(filename)

    if raw_attachments and not images:
        # Nothing usable -- report why instead of silently sending a bare prompt.
        return JSONResponse(
            {
                "ok": False,
                "error": "No usable attachment could be read.",
                "errors": errors,
                "state": state.snapshot(),
            },
            status_code=400,
        )

    if state.turn_lock.locked():
        raise HTTPException(status_code=429, detail="Busy generating another turn.")

    answer_parts: List[str] = []
    thoughts_parts: List[str] = []
    turn_error = ""
    async with state.turn_lock:
        async for ev in execute_web_turn(
            ext,
            text,
            images,
            apply_prefix=True,
            new_chat=new_chat,
            model_alias="gemini-web",
        ):
            kind = ev.get("kind")
            if kind == "delta":
                answer_parts.append(str(ev.get("text") or ""))
            elif kind == "thought":
                thoughts_parts.append(str(ev.get("text") or ""))
            elif kind == "error":
                turn_error = str(ev.get("error") or ev.get("code") or "turn failed")
            elif kind == "done":
                break

    answer = "".join(answer_parts).strip()
    ok = bool(answer) and not turn_error
    return JSONResponse(
        {
            "ok": ok,
            "answer": answer,
            "thoughts": "".join(thoughts_parts),
            "error": turn_error if turn_error else ("" if answer else "Gemini returned an empty answer."),
            "attachments_sent": used,
            "attachment_errors": errors,
            "state": state.snapshot(),
        }
    )


@app.post("/api/media/open")
async def api_open_media(request: Request) -> JSONResponse:
    body = await _read_optional_json(request)
    filename = str(body.get("filename") or "")
    # Only inert, previewable types may be handed to the OS default handler: a .bat/.exe/
    # .ps1/.lnk that Gemini Web dropped into MEDIA_DIR must never be executed this way.
    target = state.media_store.resolve_openable_path(filename)
    if not target:
        raise HTTPException(status_code=400, detail="File type is not openable.")
    ok, err = await asyncio.to_thread(open_local_path, target)
    if ok:
        return JSONResponse({"ok": True})
    return JSONResponse({"ok": False, "error": err or "Failed to open media file"})


if __name__ == "__main__":
    import uvicorn

    cfg = load_config()
    host = str(cfg.get("host") or "127.0.0.1")
    port = int(cfg.get("port") or 18765)
    pid_path = LOGS_DIR / "bridge.pid"
    pid_path.write_text(str(os.getpid()), encoding="utf-8")
    # Disable Uvicorn access_log so WebSocket URLs containing ?token=... are never logged.
    # ws_max_size: base64 of a 50MB @attach: file is ~67MB, so raise uvicorn's 16MB default.
    uvicorn.run(
        app,
        host=host,
        port=port,
        log_level="warning",
        access_log=False,
        ws_max_size=96 * 1024 * 1024,
    )

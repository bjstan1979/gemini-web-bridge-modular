"""Headless Python SDK & JSONL CLI for Gemini Web Bridge.

Zero TUI dependencies (`rich` / `prompt_toolkit` are NOT imported here).
Designed for scripts, AI agents, CI pipelines, and WSL automation:
  - Programmatic API: ``GeminiBridgeClient``
  - Headless CLI: ``python3 -m bridge.sdk <health|state|ask|progress|download|upload|new|stop>``
"""

from __future__ import annotations

import argparse
import json
import math
import mimetypes
import os
import sys
from pathlib import Path

from bridge.turn_errors import detect_turn_error_code
from typing import Any, Dict, Iterator, List, Optional, Tuple, Union

import httpx

ROOT_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT_DIR / "config.json"
SECRETS_PATH = ROOT_DIR / "secrets.json"

EXIT_OK = 0
EXIT_AUTH_OR_CONFIG = 2
EXIT_UNREACHABLE = 3
EXIT_REMOTE_ERROR = 4


class BridgeError(RuntimeError):
    """Structured error raised by GeminiBridgeClient with deterministic CLI exit codes."""

    def __init__(self, message: str, *, status_code: int = 0, exit_code: int = EXIT_REMOTE_ERROR) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.exit_code = exit_code


def _same_origin(url: str, base_url: str) -> bool:
    """True when ``url`` targets the bridge origin (scheme/host/port)."""
    from urllib.parse import urlsplit

    a = urlsplit(url)
    b = urlsplit(base_url)
    if not a.scheme and not a.netloc:
        return True  # relative bridge paths are always same-origin
    return (
        a.scheme.lower() == b.scheme.lower()
        and (a.hostname or "").lower() == (b.hostname or "").lower()
        and (a.port or (443 if a.scheme.lower() == "https" else 80))
        == (b.port or (443 if b.scheme.lower() == "https" else 80))
    )


def safe_local_target(dest: Path, name: str) -> Path:
    """Resolve a download filename inside ``dest``; reject empty/dot/traversal names."""
    clean = str(name or "").replace("\\", "/")
    base = clean.rsplit("/", 1)[-1]
    if not base or base in {".", ".."} or any(part in {"", ".", ".."} for part in clean.split("/")):
        raise BridgeError(f"Unsafe download filename: {name!r}", exit_code=EXIT_AUTH_OR_CONFIG)
    root = Path(dest).expanduser().resolve()
    target = (root / base).resolve()
    if not target.is_relative_to(root):
        raise BridgeError(f"Unsafe download filename: {name!r}", exit_code=EXIT_AUTH_OR_CONFIG)
    return target


def _json_response(resp: httpx.Response) -> Dict[str, Any]:
    """Decode a bridge JSON body with a structured error on non-JSON responses."""
    try:
        data = resp.json()
    except Exception as exc:
        raise BridgeError(
            f"Bridge returned non-JSON response: {resp.text[:240]}",
            status_code=resp.status_code,
            exit_code=EXIT_REMOTE_ERROR,
        ) from exc
    if not isinstance(data, dict):
        raise BridgeError(
            f"Bridge returned unexpected JSON response: {resp.text[:240]}",
            status_code=resp.status_code,
            exit_code=EXIT_REMOTE_ERROR,
        )
    return data


def load_connection_settings(
    base_url: Optional[str] = None,
    token: Optional[str] = None,
) -> Tuple[str, str]:
    """Resolve bridge base URL and auth token from args -> env -> config/secrets files."""
    resolved_url = (base_url or os.environ.get("GWB_BASE_URL") or "").strip().rstrip("/")
    resolved_token = (token if token is not None else os.environ.get("GWB_TOKEN") or "").strip()

    if not resolved_url:
        host = "127.0.0.1"
        port = 18765
        if CONFIG_PATH.exists():
            try:
                cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
                host = str(cfg.get("host") or host)
                port = int(cfg.get("port") or port)
            except Exception:
                pass
        resolved_url = f"http://{host}:{port}"

    if not resolved_token and SECRETS_PATH.exists():
        try:
            sec = json.loads(SECRETS_PATH.read_text(encoding="utf-8-sig"))
            # 兼容 server.py 写入的 bridge_token 键名与旧版 token 键名
            resolved_token = str(sec.get("bridge_token") or sec.get("token") or "").strip()
        except Exception:
            pass

    return resolved_url, resolved_token


class GeminiBridgeClient:
    """Thin, synchronous, zero-TUI HTTP/SSE client for Gemini Web Bridge."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        token: Optional[str] = None,
        *,
        session_id: Optional[str] = None,
        timeout: float = 180.0,
        http_client: Optional[Any] = None,
    ) -> None:
        self.base_url, self.token = load_connection_settings(base_url, token)
        self.session_id = (
            session_id if session_id is not None else os.environ.get("GWB_SESSION") or ""
        ).strip()
        self.timeout = float(timeout)
        if not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ValueError("timeout must be a positive finite number of seconds")
        self._owns_client = http_client is None
        if http_client is not None:
            self._client = http_client
        else:
            # Never bake x-goog-api-key into client-level default headers so foreign
            # hosts (e.g. an external stream_url) can never receive the bridge token.
            self._client = httpx.Client(
                trust_env=False,
                timeout=self.timeout,
            )

    def _default_headers(self, url: Optional[str] = None) -> Dict[str, str]:
        headers: Dict[str, str] = {}
        # Never leak the bridge token to a foreign host (e.g. a stream_url).
        if self.token and (url is None or _same_origin(url, self.base_url)):
            headers["x-goog-api-key"] = self.token
        if self.session_id:
            headers["X-Bridge-Session"] = self.session_id
        if self.timeout and self.timeout > 0:
            headers["X-Bridge-Timeout"] = str(int(round(self.timeout)))
        return headers

    def close(self) -> None:
        if self._owns_client and hasattr(self._client, "close"):
            self._client.close()

    def __enter__(self) -> "GeminiBridgeClient":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _url(self, path: str) -> str:
        if path.startswith("http://") or path.startswith("https://"):
            return path
        if not path.startswith("/"):
            path = "/" + path
        return f"{self.base_url}{path}" if self.base_url else path

    def _request(
        self,
        method: str,
        path: str,
        *,
        headers: Optional[Dict[str, str]] = None,
        **kwargs: Any,
    ) -> httpx.Response:
        url = self._url(path)
        merged_headers = self._default_headers(url)
        if headers:
            merged_headers.update(headers)
        try:
            resp = self._client.request(method, url, headers=merged_headers, **kwargs)
        except httpx.HTTPError as e:
            raise BridgeError(f"Bridge unreachable: {e}", exit_code=EXIT_UNREACHABLE) from e

        if resp.status_code in (401, 403):
            raise BridgeError(
                f"Authentication failed ({resp.status_code}): {resp.text[:240]}",
                status_code=resp.status_code,
                exit_code=EXIT_AUTH_OR_CONFIG,
            )
        if resp.status_code == 503:
            raise BridgeError(
                f"Extension or bridge unavailable (503): {resp.text[:240]}",
                status_code=503,
                exit_code=EXIT_UNREACHABLE,
            )
        if resp.status_code >= 400:
            raise BridgeError(
                f"Bridge HTTP {resp.status_code}: {resp.text[:300]}",
                status_code=resp.status_code,
                exit_code=EXIT_REMOTE_ERROR,
            )
        return resp

    def health(self) -> Dict[str, Any]:
        return _json_response(self._request("GET", "/api/health"))

    def state(self) -> Dict[str, Any]:
        return _json_response(self._request("GET", "/api/state"))

    def slots(self) -> Dict[str, Any]:
        return _json_response(self._request("GET", "/api/slots"))

    def close_slot(self, slot_id: str) -> Dict[str, Any]:
        from urllib.parse import quote
        return _json_response(self._request("POST", f"/api/slots/{quote(str(slot_id), safe='')}/close"))

    def stop_turn(self) -> Dict[str, Any]:
        return _json_response(self._request("POST", "/api/turn/stop"))

    def progress(self, target: str = "", *, full: bool = False) -> Dict[str, Any]:
        # 与 server.py 的 GET /api/progress 查询参数协议对齐
        return _json_response(
            self._request(
                "GET",
                "/api/progress",
                params={"target": target, "full": str(bool(full)).lower()},
            )
        )

    def list_files(self) -> Dict[str, Any]:
        # 与 server.py 的 GET /api/files/remote 路径对齐
        return _json_response(self._request("GET", "/api/files/remote"))

    def upload_stream(
        self,
        file_path: Union[str, Path],
        *,
        source: str = "upload",
        mime_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Stream a local file as raw binary bytes to POST /api/media/stream (zero base64)."""
        p = Path(file_path).expanduser().resolve()
        if not p.is_file():
            raise BridgeError(f"File not found: {p}", exit_code=EXIT_AUTH_OR_CONFIG)
        resolved_mime = mime_type or mimetypes.guess_type(p.name)[0] or "application/octet-stream"

        def _iter_chunks() -> Iterator[bytes]:
            with p.open("rb") as f:
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    yield chunk

        resp = self._request(
            "POST",
            "/api/media/stream",
            params={"filename": p.name, "source": source},
            headers={"Content-Type": resolved_mime},
            content=_iter_chunks(),
        )
        return _json_response(resp)

    def download_files(
        self,
        target: str = "latest",
        dest: Optional[Union[str, Path]] = None,
        *,
        as_file: bool = False,
    ) -> Dict[str, Any]:
        """Trigger generated-file capture and optionally stream files to a local path."""
        data = _json_response(self._request(
            "POST",
            "/api/files/download",
            json={"target": target},
        ))

        files = list(data.get("files") or [])
        saved_paths: List[str] = []
        if dest is not None and files:
            dest_path = Path(dest).expanduser()
            if as_file and len(files) == 1:
                dest_path.parent.mkdir(parents=True, exist_ok=True)
            else:
                dest_path.mkdir(parents=True, exist_ok=True)

            for item in files:
                fname = str(item.get("filename") or "gemini_file")
                stream_url = str(item.get("stream_url") or item.get("http_url") or "")
                if not stream_url:
                    continue
                target_file = (
                    dest_path.resolve()
                    if (as_file and len(files) == 1)
                    else safe_local_target(dest_path, fname)
                )
                r = self._request("GET", stream_url)
                target_file.write_bytes(r.content)
                saved_paths.append(str(target_file.resolve()))

        data["saved_paths"] = saved_paths
        return data

    def ask_stream(
        self,
        prompt: str,
        *,
        model: str = "gemini-web",
        resume: Optional[str] = None,
    ) -> Iterator[Dict[str, Any]]:
        """Stream SSE chunks from /v1beta/models/{model}:streamGenerateContent?alt=sse."""
        from urllib.parse import quote
        path = f"/v1beta/models/{quote(str(model), safe='')}:streamGenerateContent?alt=sse"
        payload = {"contents": [{"role": "user", "parts": [{"text": prompt}]}]}
        url = self._url(path)
        headers = self._default_headers(url)
        headers["Content-Type"] = "application/json"
        if resume and str(resume).strip():
            headers["X-Bridge-Resume"] = str(resume).strip()

        try:
            with self._client.stream(
                "POST",
                url,
                headers=headers,
                json=payload,
            ) as resp:
                if resp.status_code in (401, 403):
                    body = resp.read().decode("utf-8", errors="replace")
                    raise BridgeError(
                        f"Authentication failed ({resp.status_code}): {body[:240]}",
                        status_code=resp.status_code,
                        exit_code=EXIT_AUTH_OR_CONFIG,
                    )
                if resp.status_code == 503:
                    body = resp.read().decode("utf-8", errors="replace")
                    raise BridgeError(
                        f"Extension unavailable (503): {body[:240]}",
                        status_code=503,
                        exit_code=EXIT_UNREACHABLE,
                    )
                if resp.status_code >= 400:
                    body = resp.read().decode("utf-8", errors="replace")
                    raise BridgeError(
                        f"Bridge HTTP {resp.status_code}: {body[:300]}",
                        status_code=resp.status_code,
                        exit_code=EXIT_REMOTE_ERROR,
                    )

                for raw_line in resp.iter_lines():
                    if not raw_line or not raw_line.startswith("data:"):
                        continue
                    chunk_str = raw_line[5:].strip()
                    if not chunk_str or chunk_str == "[DONE]":
                        continue
                    try:
                        obj = json.loads(chunk_str)
                    except json.JSONDecodeError:
                        continue
                    cands = obj.get("candidates") or []
                    text_piece = ""
                    thought_piece = ""
                    finish_reason = None
                    if cands and isinstance(cands[0], dict):
                        parts = (cands[0].get("content") or {}).get("parts") or []
                        text_piece = "".join(
                            str(p.get("text") or "")
                            for p in parts
                            if isinstance(p, dict) and not p.get("thought")
                        )
                        thought_piece = "".join(
                            str(p.get("text") or "")
                            for p in parts
                            if isinstance(p, dict) and p.get("thought")
                        )
                        finish_reason = cands[0].get("finishReason")
                    yield {
                        "event": "done" if finish_reason else "delta",
                        "text": text_piece,
                        "thought": thought_piece,
                        "finish_reason": finish_reason,
                        "raw": obj,
                    }
        except httpx.HTTPError as e:
            raise BridgeError(f"Bridge stream error: {e}", exit_code=EXIT_UNREACHABLE) from e

    def ask(
        self,
        prompt: str,
        *,
        model: str = "gemini-web",
        stream: bool = False,
        resume: Optional[str] = None,
    ) -> str:
        """Send a prompt and return the complete response text."""
        if stream:
            chunks: List[str] = []
            for ev in self.ask_stream(prompt, model=model, resume=resume):
                if ev.get("text"):
                    chunks.append(str(ev["text"]))
            return "".join(chunks)

        from urllib.parse import quote
        path = f"/v1beta/models/{quote(str(model), safe='')}:generateContent"
        payload = {"contents": [{"role": "user", "parts": [{"text": prompt}]}]}
        extra_headers = {"X-Bridge-Resume": str(resume).strip()} if (resume and str(resume).strip()) else None
        data = _json_response(self._request("POST", path, json=payload, headers=extra_headers))
        cands = data.get("candidates") or []
        if not cands or not isinstance(cands[0], dict):
            return ""
        parts = (cands[0].get("content") or {}).get("parts") or []
        return "".join(
            str(p.get("text") or "")
            for p in parts
            if isinstance(p, dict) and not p.get("thought")
        )

    def new_chat(self) -> str:
        return self.ask("/new", stream=False)

    def list_history(self) -> str:
        return self.ask("/history", stream=False)

    def switch_history(self, target: str) -> str:
        return self.ask(f"/history {target}".strip(), stream=False)


def _build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python3 -m bridge.sdk",
        description="Headless SDK CLI for Gemini Web Bridge (zero TUI dependencies).",
    )
    p.add_argument("--base-url", default=None, help="Bridge base URL (default: from config.json / GWB_BASE_URL)")
    p.add_argument("--token", default=None, help="Bridge API token (default: from secrets.json / GWB_TOKEN)")
    p.add_argument("--session", default=None, help="Sticky session key for isolated concurrent slot (or GWB_SESSION)")
    p.add_argument("--timeout", type=_positive_timeout, default=180.0, help="HTTP request timeout in seconds")

    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("health", help="Check bridge health JSON")
    sub.add_parser("state", help="Fetch full bridge & extension state JSON")
    sub.add_parser("slots", help="List concurrent background window slots JSON")
    sub.add_parser("new", help="Start a new Gemini chat")
    sub.add_parser("stop", help="Stop the active generation turn")
    sub.add_parser("history", help="List historical Gemini Web conversations")
    p_res = sub.add_parser("resume", help="Resume a historical Gemini Web conversation")
    p_res.add_argument("target", help="History index, conversation ID, URL, or title keyword")

    p_ask = sub.add_parser("ask", help="Send a prompt to Gemini")
    p_ask.add_argument("prompt", nargs="*", help="Prompt text (reads stdin if omitted)")
    p_ask.add_argument("--model", default="gemini-web")
    p_ask.add_argument("-r", "--resume", default=None, help="Resume an existing conversation before sending prompt")
    p_ask.add_argument("--stream", action="store_true", help="Stream tokens as they arrive")
    p_ask.add_argument("--jsonl", action="store_true", help="Emit JSONL events instead of plain text")

    p_prog = sub.add_parser("progress", help="Inspect current or history conversation progress")
    p_prog.add_argument("target", nargs="?", default="", help="Optional history index/title")
    p_prog.add_argument("--full", action="store_true", help="Return full reply instead of preview")

    p_dl = sub.add_parser("download", help="Capture and download Gemini-generated files")
    p_dl.add_argument("target", nargs="?", default="latest", help="latest | all | index | filename")
    p_dl.add_argument("--dest", default=None, help="Local directory or file path")
    p_dl.add_argument("--as-file", action="store_true", help="Treat --dest as exact output file path")

    p_up = sub.add_parser("upload", help="Stream a local file to /api/media/stream")
    p_up.add_argument("file", help="Path to local file")
    p_up.add_argument("--source", default="upload")

    return p


def _positive_timeout(value: str) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError("--timeout must be a positive number of seconds") from None
    if not math.isfinite(parsed) or parsed <= 0:
        raise argparse.ArgumentTypeError("--timeout must be a positive number of seconds")
    return parsed


def main(argv: Optional[List[str]] = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    try:
        with GeminiBridgeClient(
            base_url=args.base_url,
            token=args.token,
            session_id=args.session,
            timeout=args.timeout,
        ) as client:
            if args.cmd == "health":
                print(json.dumps(client.health(), ensure_ascii=False))
                return EXIT_OK

            if args.cmd == "state":
                print(json.dumps(client.state(), ensure_ascii=False))
                return EXIT_OK

            if args.cmd == "slots":
                print(json.dumps(client.slots(), ensure_ascii=False))
                return EXIT_OK

            if args.cmd == "new":
                print(json.dumps({"ok": True, "text": client.new_chat()}, ensure_ascii=False))
                return EXIT_OK

            if args.cmd == "stop":
                print(json.dumps(client.stop_turn(), ensure_ascii=False))
                return EXIT_OK

            if args.cmd == "history":
                print(json.dumps({"ok": True, "text": client.list_history()}, ensure_ascii=False))
                return EXIT_OK

            if args.cmd == "resume":
                txt = client.switch_history(args.target)
                ok = not txt.lstrip().startswith("**Failed to resume") and "未能切换历史会话" not in txt
                print(json.dumps({"ok": ok, "text": txt}, ensure_ascii=False))
                return EXIT_OK if ok else EXIT_REMOTE_ERROR

            if args.cmd == "progress":
                print(json.dumps(client.progress(args.target, full=args.full), ensure_ascii=False))
                return EXIT_OK

            if args.cmd == "download":
                res = client.download_files(args.target, dest=args.dest, as_file=args.as_file)
                print(json.dumps(res, ensure_ascii=False))
                return EXIT_OK

            if args.cmd == "upload":
                res = client.upload_stream(args.file, source=args.source)
                print(json.dumps(res, ensure_ascii=False))
                return EXIT_OK

            if args.cmd == "ask":
                prompt = " ".join(args.prompt).strip()
                if not prompt and not sys.stdin.isatty():
                    prompt = sys.stdin.read().strip()
                if not prompt:
                    raise BridgeError("Prompt is empty.", exit_code=EXIT_AUTH_OR_CONFIG)
                if args.stream or args.jsonl:
                    chunks: List[str] = []
                    ask_extra = {'resume': args.resume} if args.resume else {}
                    for ev in client.ask_stream(prompt, model=args.model, **ask_extra):
                        if args.jsonl:
                            print(
                                json.dumps(
                                    {
                                        "event": ev["event"],
                                        "text": ev["text"],
                                        "finish_reason": ev["finish_reason"],
                                    },
                                    ensure_ascii=False,
                                ),
                                flush=True,
                            )
                        elif ev["text"]:
                            sys.stdout.write(ev["text"])
                            sys.stdout.flush()
                        if ev.get("text"):
                            chunks.append(str(ev["text"]))
                    if not args.jsonl:
                        sys.stdout.write("\n")
                        sys.stdout.flush()
                    joined = "".join(chunks)
                    if detect_turn_error_code(joined) or joined.lstrip().startswith("**Failed to resume conversation"):
                        return EXIT_REMOTE_ERROR
                else:
                    ask_extra = {'resume': args.resume} if args.resume else {}
                    text = client.ask(prompt, model=args.model, stream=False, **ask_extra)
                    print(text)
                    if detect_turn_error_code(text) or text.lstrip().startswith("**Failed to resume conversation"):
                        return EXIT_REMOTE_ERROR
                return EXIT_OK

    except BridgeError as e:
        print(json.dumps({"ok": False, "error": str(e), "status_code": e.status_code}, ensure_ascii=False), file=sys.stderr)
        return e.exit_code
    except KeyboardInterrupt:
        return 130

    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())

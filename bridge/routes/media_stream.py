"""Binary HTTP streaming data-plane routes for large media/file transfer.

Decouples large binary payloads (up to 50MB) from the JSON WebSocket control plane:
  - POST /api/media/stream       : Authenticated chunked binary upload (zero base64 bloat)
  - GET  /api/media/stream/{name}: Chunked binary StreamingResponse download
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import quote
from typing import Any, Callable, Iterator
from urllib.parse import quote, unquote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from bridge.core.auth import verify_bridge_auth
from bridge.gemini_sse import MAX_ATTACH_BYTES

_STREAM_CHUNK_SIZE = 64 * 1024


def build_media_stream_router(get_state: Callable[[], Any]) -> APIRouter:
    router = APIRouter(tags=["media-stream"])

    @router.post("/api/media/stream")
    async def api_stream_upload_media(request: Request) -> JSONResponse:
        state = get_state()
        verify_bridge_auth(request, state.token)

        raw_name = (
            unquote(
                request.query_params.get("filename")
                or request.headers.get("x-filename")
                or "gemini_file"
            ).strip()
            or "gemini_file"
        )
        mime_type = (
            request.query_params.get("mime_type")
            or request.headers.get("x-mime-type")
            or request.headers.get("content-type")
            or "application/octet-stream"
        ).split(";")[0].strip()
        source = (
            request.query_params.get("source")
            or request.headers.get("x-source")
            or "gemini_file"
        ).strip() or "gemini_file"
        alt = unquote(request.query_params.get("alt") or request.headers.get("x-alt") or raw_name).strip() or raw_name

        # Fail fast if declared Content-Length already exceeds MAX_ATTACH_BYTES
        cl_hdr = request.headers.get("content-length")
        if cl_hdr:
            try:
                if int(cl_hdr) > MAX_ATTACH_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=f"Stream upload exceeds {MAX_ATTACH_BYTES // (1024 * 1024)} MB limit.",
                    )
            except ValueError:
                pass

        # Enforce size limit incrementally while streaming chunks
        buf = bytearray()
        async for chunk in request.stream():
            if not chunk:
                continue
            buf.extend(chunk)
            if len(buf) > MAX_ATTACH_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail=f"Stream upload exceeds {MAX_ATTACH_BYTES // (1024 * 1024)} MB limit.",
                )

        if not buf:
            raise HTTPException(status_code=400, detail="Empty stream upload.")

        if source in ("gemini_file", "generated"):
            rec = state.media_store.save_downloaded_file(
                bytes(buf),
                filename=raw_name,
                mime_type=mime_type,
                source=source,
                alt=alt,
            )
        else:
            rec = state.media_store.save_bytes(
                bytes(buf),
                mime_type=mime_type,
                source=source,
                alt=alt,
                original_filename=raw_name,
            )
        stream_url = f"/api/media/stream/{quote(str(rec['filename']), safe='')}"
        rec_out = dict(rec)
        rec_out["stream_url"] = stream_url
        await state.broadcast_companion({"type": "MEDIA_ADDED", "item": rec_out})
        return JSONResponse({"ok": True, "item": rec_out, "record": rec_out, "stream_url": stream_url})

    @router.get("/api/media/stream/{filename}")
    async def api_stream_download_media(filename: str, request: Request) -> StreamingResponse:
        state = get_state()
        verify_bridge_auth(request, state.token)

        target: Path | None = state.media_store.resolve_safe_path(filename)
        if not target:
            raise HTTPException(status_code=404, detail="Media file not found.")

        def _iter_file() -> Iterator[bytes]:
            with target.open("rb") as fh:
                while True:
                    data = fh.read(_STREAM_CHUNK_SIZE)
                    if not data:
                        break
                    yield data

        # 构造 RFC 5987 兼容的 Content-Disposition，避免中文/非 ASCII 文件名触发 latin-1 编码崩溃
        ascii_name = target.name.encode("ascii", "ignore").decode("ascii").replace('"', "_").replace("\\", "_") or "download"
        utf8_name = quote(target.name, safe="")
        return StreamingResponse(
            _iter_file(),
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{utf8_name}',
                "Content-Length": str(target.stat().st_size),
            },
        )

    return router

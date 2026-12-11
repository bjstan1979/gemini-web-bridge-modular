"""Media/file persistence store for attachments received from Gemini Web or uploaded via Companion UI."""

from __future__ import annotations

import base64
import json
import mimetypes
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote

# 过滤路径非法字符、Windows cmd.exe 及 PowerShell 元字符（含 Unicode 智能引号），防止命令注入或文件系统错误
_UNSAFE_FILENAME_RE = re.compile(r'[<>:"/\\|?*&^%!`;$\u2018\u2019\u201a\u201b\u201c\u201d\x00-\x1f]')
_SAFE_EXT_RE = re.compile(r"^\.[a-z0-9]{1,10}$")
_WIN_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

MIME_TO_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "application/zip": ".zip",
    "application/x-zip-compressed": ".zip",
    "application/pdf": ".pdf",
    "application/msword": ".doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.ms-excel": ".xls",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.ms-powerpoint": ".ppt",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "text/csv": ".csv",
    "text/plain": ".txt",
    "text/markdown": ".md",
    "application/json": ".json",
    "application/xml": ".xml",
    "text/xml": ".xml",
}

# File extensions shown in the companion gallery as a clickable preview rather
# than a broken <img>. Everything else renders as a generic file card.
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}

# `POST /api/media/open` hands the file to the OS default handler (os.startfile /
# Start-Process). That must never be allowed for script/executable payloads that
# Gemini Web can place in MEDIA_DIR, so opening is restricted to inert, previewable
# document/media types. Anything else stays available for download only.
OPENABLE_MEDIA_EXTS = IMAGE_EXTS | {
    ".bmp",
    ".pdf",
    ".txt",
    ".md",
    ".csv",
    ".json",
    ".log",
    ".mp3",
    ".wav",
    ".ogg",
    ".mp4",
    ".webm",
    ".doc",
    ".docx",
    ".xls",
    ".xlsx",
    ".ppt",
    ".pptx",
    ".zip",
}


class MediaStore:
    def __init__(self, media_dir: Path, base_http_url: str = "http://127.0.0.1:18765") -> None:
        self.media_dir = media_dir
        self.media_dir.mkdir(parents=True, exist_ok=True)
        self.base_http_url = base_http_url.rstrip("/")
        self.index_path = self.media_dir / "_index.json"
        self._items: List[Dict[str, Any]] = self._load_index()

    def _load_index(self) -> List[Dict[str, Any]]:
        if self.index_path.exists():
            try:
                data = json.loads(self.index_path.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    return [
                        item
                        for item in data
                        if isinstance(item, dict)
                        and item.get("filename")
                        and (self.media_dir / str(item["filename"])).is_file()
                    ]
            except Exception:
                pass
        # Rebuild from existing image files on disk
        items: List[Dict[str, Any]] = []
        for p in sorted(self.media_dir.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
            if not p.is_file() or p.name.startswith("_"):
                continue
            if p.suffix.lower() not in IMAGE_EXTS:
                # Disk rebuild only auto-indexes images; other files are added
                # via save_bytes()/save_base64_image() with an explicit record.
                continue
            items.append(self._build_record(p, source="disk", alt=p.stem))
        return items

    def _save_index(self) -> None:
        try:
            self.index_path.write_text(
                json.dumps(self._items[:200], ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass

    def _next_filename(self, ext: str, prefix: str = "") -> str:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        base = f"{prefix}{stamp}" if prefix else stamp
        for seq in range(1, 100):
            candidate = f"{base}_{seq:02d}{ext}"
            if not (self.media_dir / candidate).exists():
                return candidate
        return f"{base}_{int(datetime.now().timestamp() * 1000)}{ext}"

    def _build_record(self, path: Path, source: str, alt: str = "", mime_type: Optional[str] = None) -> Dict[str, Any]:
        mime = mime_type or mimetypes.guess_type(str(path))[0] or "image/png"
        try:
            file_url = path.resolve().as_uri()
        except ValueError:
            abs_posix = path.resolve().as_posix().lstrip("/")
            file_url = f"file:///{quote(abs_posix, safe='/:')}"
        return {
            "id": path.stem,
            "filename": path.name,
            "path": str(path.resolve()),
            "file_url": file_url,
            "http_url": f"/media/{quote(path.name, safe='')}",
            "mime_type": mime,
            "size_bytes": path.stat().st_size if path.exists() else 0,
            "source": source,
            "alt": alt or path.name,
            "created_at": datetime.now().isoformat(timespec="seconds"),
        }

    def save_base64_image(
        self,
        data_base64: str,
        mime_type: str = "image/png",
        source: str = "gemini",
        alt: str = "",
    ) -> Dict[str, Any]:
        raw = base64.b64decode(data_base64)
        ext = MIME_TO_EXT.get(mime_type.lower().split(";")[0].strip(), ".png")
        if ext not in IMAGE_EXTS:
            ext = ".png"
        filename = self._next_filename(ext)
        dest = self.media_dir / filename
        dest.write_bytes(raw)
        rec = self._build_record(dest, source=source, alt=alt, mime_type=mime_type)
        self._items.insert(0, rec)
        self._items = self._items[:200]
        self._save_index()
        return rec

    def save_bytes(
        self,
        raw_bytes: bytes,
        mime_type: str = "image/png",
        source: str = "upload",
        alt: str = "",
        original_filename: str = "",
    ) -> Dict[str, Any]:
        # Prefer the real extension from the uploaded filename so zip/doc/etc.
        # are not mislabeled as .png (Gemini uses the filename to sniff the type).
        raw_ext = Path(original_filename).suffix.lower() if original_filename else ""
        original_ext = raw_ext if _SAFE_EXT_RE.fullmatch(raw_ext) else ""
        ext = original_ext or MIME_TO_EXT.get(mime_type.lower().split(";")[0].strip(), ".png")
        filename = self._next_filename(ext, prefix="up_")
        dest = self.media_dir / filename
        dest.write_bytes(raw_bytes)
        rec = self._build_record(dest, source=source, alt=alt, mime_type=mime_type)
        self._items.insert(0, rec)
        self._items = self._items[:200]
        self._save_index()
        return rec

    def _sanitize_download_filename(self, filename: str, mime_type: str = "") -> str:
        raw = str(filename or "").replace("\x00", "").replace("\\", "/")
        base = Path(raw).name.strip().lstrip(".")
        base = _UNSAFE_FILENAME_RE.sub("_", base).strip(" .")
        if not base or base.startswith("_"):
            base = "gemini_file" + (base if base.startswith("_") else "")
        # 限制主文件名长度，防止超长文件名触发 Linux/WSL 的 File name too long 错误
        stem = (Path(base).stem or "gemini_file")[:120]
        if stem.upper() in _WIN_RESERVED_NAMES:
            stem = f"file_{stem}"
        raw_ext = Path(base).suffix.lower()
        ext = raw_ext if _SAFE_EXT_RE.fullmatch(raw_ext) else ""
        norm_mime = (mime_type or "").lower().split(";")[0].strip()
        if not ext and norm_mime and norm_mime != "application/octet-stream":
            ext = MIME_TO_EXT.get(norm_mime, "") or (mimetypes.guess_extension(norm_mime) or "")
        return f"{stem}{ext}"

    def _unique_download_filename(self, clean_name: str) -> str:
        if not (self.media_dir / clean_name).exists():
            return clean_name
        p = Path(clean_name)
        stem, ext = p.stem, p.suffix
        for idx in range(2, 1000):
            candidate = f"{stem}_{idx}{ext}"
            if not (self.media_dir / candidate).exists():
                return candidate
        return f"{stem}_{int(datetime.now().timestamp() * 1000)}{ext}"

    def save_downloaded_file(
        self,
        raw_bytes: bytes,
        filename: str = "",
        mime_type: str = "application/octet-stream",
        source: str = "gemini_file",
        alt: str = "",
    ) -> Dict[str, Any]:
        """Save a file downloaded from Gemini Web with a sanitized, collision-safe filename."""
        clean_name = self._unique_download_filename(
            self._sanitize_download_filename(filename, mime_type)
        )
        dest = self.media_dir / clean_name
        dest.write_bytes(raw_bytes)
        norm_mime = (mime_type or "").split(";")[0].strip().lower()
        if not norm_mime or norm_mime == "application/octet-stream":
            norm_mime = mimetypes.guess_type(str(dest))[0] or "application/octet-stream"
        rec = self._build_record(dest, source=source, alt=alt or clean_name, mime_type=norm_mime)
        self._items.insert(0, rec)
        self._items = self._items[:200]
        self._save_index()
        return rec

    def list_media(self, limit: int = 60) -> List[Dict[str, Any]]:
        self._items = [
            it
            for it in self._items
            if isinstance(it, dict) and it.get("filename") and (self.media_dir / str(it["filename"])).is_file()
        ]
        return self._items[:limit]

    def resolve_safe_path(self, filename: str) -> Optional[Path]:
        if not filename or "/" in filename or "\\" in filename or ".." in filename:
            return None
        # 禁止暴露内部索引文件（含服务器绝对路径；兼容大小写不敏感文件系统）
        if filename.lower() == "_index.json":
            return None
        target = (self.media_dir / filename).resolve()
        if target.parent != self.media_dir.resolve() or target.name.lower() == "_index.json" or not target.is_file():
            return None
        return target

    def resolve_openable_path(self, filename: str) -> Optional[Path]:
        """Like resolve_safe_path, but only for inert file types safe to hand to the OS."""
        target = self.resolve_safe_path(filename)
        if target is None:
            return None
        if target.suffix.lower() not in OPENABLE_MEDIA_EXTS:
            return None
        return target

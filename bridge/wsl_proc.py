"""WSL (Windows Subsystem for Linux) interop, path translation, and high-speed process helpers.

Used by scripts/wsl/*.sh, bridge/wsl_launcher.py, bridge/server.py, bridge/cli.py,
bridge/gemini_sse.py, and bridge/features/context_inject.py to provide fast, native WSL1/WSL2 support:
  1. Reliable WSL detection (env vars + /proc/version).
  2. Cached bidirectional WSL <-> Windows path conversion (pure-Python /mnt/<drive> fast path + LRU cache).
  3. Disk-backed WSL environment cache (logs/.wsl_env_cache.json) eliminating repeated cmd.exe/wslpath forks.
  4. Ext4-manifest-driven incremental NTFS staging for Chromium --user-data-dir & --load-extension
     (avoids 9P /mnt/c directory walks when unchanged and prevents Chromium UNC lock errors).
  5. Zero-fork Linux /proc/net/tcp + /proc/<pid> port discovery & strict project process ownership checks.
  6. Persistent resident Windows PowerShell Win32 worker (WSLWinWorker) that compiles WinVis C# ONCE
     and serves visibility/launch/PID/open-path RPCs over stdin/stdout in ~10ms instead of 2-4s cold starts.
"""

from __future__ import annotations

import argparse
import atexit
import base64
import functools
import hashlib
import json
import os
import re
import select
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_WIN_DRIVE_RE = re.compile(r"^([A-Za-z]):[\\/](.*)$")
_MNT_DRIVE_RE = re.compile(r"^/mnt/([A-Za-z])(?:/(.*))?$")
_SS_PID_RE = re.compile(r"pid=(\d+)")

_LOCALAPPDATA_CACHE: Optional[str] = None


def _read_proc_version() -> str:
    try:
        return Path("/proc/version").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def is_wsl() -> bool:
    """Return True when running inside Windows Subsystem for Linux (WSL1 or WSL2)."""
    if not sys.platform.startswith("linux"):
        return False
    if os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP"):
        return True
    ver = _read_proc_version().lower()
    return ("microsoft" in ver) or ("wsl" in ver)


def is_windows_drive_path(path_str: str) -> bool:
    return bool(_WIN_DRIVE_RE.match(path_str.strip()))


def is_unc_path(path_str: str) -> bool:
    return path_str.strip().startswith("\\\\")


def find_powershell_exe() -> Optional[str]:
    """Locate Windows powershell.exe (or pwsh.exe) from WSL, even when appendWindowsPath=false."""
    for name in ("powershell.exe", "pwsh.exe"):
        found = shutil.which(name)
        if found:
            return found
    for candidate in (
        "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe",
        "/mnt/c/Program Files/PowerShell/7/pwsh.exe",
    ):
        if Path(candidate).is_file():
            return candidate
    return None


def find_cmd_exe() -> Optional[str]:
    """Locate Windows cmd.exe from WSL, even when appendWindowsPath=false."""
    found = shutil.which("cmd.exe")
    if found:
        return found
    candidate = "/mnt/c/Windows/System32/cmd.exe"
    if Path(candidate).is_file():
        return candidate
    return None


@functools.lru_cache(maxsize=512)
def _wsl_to_windows_cached(raw: str) -> Optional[str]:
    if not raw:
        return None
    if is_windows_drive_path(raw) or is_unc_path(raw):
        return raw

    p = Path(raw)
    try:
        p = p.resolve()
    except OSError:
        pass
    p_str = str(p)

    # Zero-fork pure-Python fast path for /mnt/<drive>/...
    m = _MNT_DRIVE_RE.match(p_str)
    if m:
        drive = m.group(1).upper()
        rest = (m.group(2) or "").replace("/", "\\")
        return f"{drive}:\\{rest}" if rest else f"{drive}:\\"

    # Zero-fork pure-Python fast path for WSL2 ext4 paths when WSL_DISTRO_NAME is known
    distro = os.environ.get("WSL_DISTRO_NAME", "").strip()
    if distro and p_str.startswith("/") and not shutil.which("wslpath"):
        return f"\\\\wsl.localhost\\{distro}" + p_str.replace("/", "\\")

    wslpath_bin = shutil.which("wslpath")
    if wslpath_bin:
        probe = p
        tail_parts: List[str] = []
        while not probe.exists() and probe != probe.parent:
            tail_parts.append(probe.name)
            probe = probe.parent
        try:
            proc = subprocess.run(
                [wslpath_bin, "-w", str(probe)],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if proc.returncode == 0:
                base = (proc.stdout or "").strip()
                if base:
                    if tail_parts:
                        tail = "\\".join(reversed(tail_parts))
                        return base.rstrip("\\") + "\\" + tail
                    return base
        except Exception:
            pass

    return None


def wsl_to_windows_path(path: Path | str) -> Optional[str]:
    """Convert a Linux/WSL path to a Windows path (cached, zero-fork for /mnt/<drive>)."""
    return _wsl_to_windows_cached(str(path).strip())


@functools.lru_cache(maxsize=512)
def _windows_to_wsl_cached(s: str) -> Optional[str]:
    if not s:
        return None
    if not (is_windows_drive_path(s) or is_unc_path(s)):
        return None

    # Zero-fork pure-Python fast path for standard Windows drive paths (C:\... -> /mnt/c/...)
    # Avoids spawning wslpath (~30ms) on every @img:, @file:, or mirror lookup!
    m = _WIN_DRIVE_RE.match(s)
    if m:
        drive = m.group(1).lower()
        rest = m.group(2).replace("\\", "/").lstrip("/")
        candidate = f"/mnt/{drive}/{rest}" if rest else f"/mnt/{drive}"
        # Use pure-Python mapping directly when /mnt/<drive> exists or wslpath is absent
        if Path(f"/mnt/{drive}").is_dir() or not shutil.which("wslpath"):
            return candidate

    wslpath_bin = shutil.which("wslpath")
    if wslpath_bin:
        try:
            proc = subprocess.run(
                [wslpath_bin, "-u", s],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if proc.returncode == 0:
                out = (proc.stdout or "").strip()
                if out:
                    return out
        except Exception:
            pass

    if m:
        drive = m.group(1).lower()
        rest = m.group(2).replace("\\", "/").lstrip("/")
        return f"/mnt/{drive}/{rest}" if rest else f"/mnt/{drive}"
    return None


def windows_to_wsl_path(raw: str) -> Optional[str]:
    """Convert a Windows drive or UNC path (e.g. C:\\Users\\a\\pic.png) to a WSL Linux path."""
    return _windows_to_wsl_cached(raw.strip())


def clear_path_caches() -> None:
    """Clear in-memory path and env caches (primarily for tests)."""
    global _LOCALAPPDATA_CACHE
    _LOCALAPPDATA_CACHE = None
    _wsl_to_windows_cached.cache_clear()
    _windows_to_wsl_cached.cache_clear()


# ---------------------------------------------------------------------------
# Disk-backed WSL environment cache (eliminates repeated cmd.exe / wslpath forks)
# ---------------------------------------------------------------------------


def _env_cache_path(project_root: Optional[Path]) -> Optional[Path]:
    if project_root is None:
        return None
    return project_root / "logs" / ".wsl_env_cache.json"


def _load_env_cache(project_root: Optional[Path]) -> Dict[str, Any]:
    p = _env_cache_path(project_root)
    if not p or not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("distro") == os.environ.get("WSL_DISTRO_NAME", ""):
            return data
    except Exception:
        pass
    return {}


def _save_env_cache(project_root: Optional[Path], updates: Dict[str, Any]) -> None:
    p = _env_cache_path(project_root)
    if not p:
        return
    try:
        data = _load_env_cache(project_root)
        data["distro"] = os.environ.get("WSL_DISTRO_NAME", "")
        data.update(updates)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except Exception:
        pass


def get_windows_local_appdata(project_root: Optional[Path] = None) -> Optional[str]:
    """Return the Windows host's %LOCALAPPDATA% path (in-memory + disk-cached)."""
    global _LOCALAPPDATA_CACHE
    override = os.environ.get("GWB_WSL_WIN_LOCALAPPDATA", "").strip()
    if override:
        _LOCALAPPDATA_CACHE = override
        return override

    if _LOCALAPPDATA_CACHE:
        return _LOCALAPPDATA_CACHE

    cached = _load_env_cache(project_root).get("local_appdata")
    if isinstance(cached, str) and is_windows_drive_path(cached):
        _LOCALAPPDATA_CACHE = cached
        return cached

    cmd_exe = find_cmd_exe()
    if cmd_exe:
        try:
            proc = subprocess.run(
                [cmd_exe, "/c", "echo %LOCALAPPDATA%"],
                cwd="/mnt/c" if Path("/mnt/c").is_dir() else None,
                capture_output=True,
                text=True,
                timeout=5,
            )
            if proc.returncode == 0:
                val = (proc.stdout or "").strip().splitlines()[-1].strip() if (proc.stdout or "").strip() else ""
                if val and val != "%LOCALAPPDATA%" and is_windows_drive_path(val):
                    _LOCALAPPDATA_CACHE = val
                    _save_env_cache(project_root, {"local_appdata": val})
                    return val
        except Exception:
            pass

    ps_exe = find_powershell_exe()
    if ps_exe:
        try:
            proc = subprocess.run(
                [ps_exe, "-NoProfile", "-Command", "$env:LOCALAPPDATA"],
                cwd="/mnt/c" if Path("/mnt/c").is_dir() else None,
                capture_output=True,
                text=True,
                timeout=8,
            )
            if proc.returncode == 0:
                val = (proc.stdout or "").strip().splitlines()[-1].strip() if (proc.stdout or "").strip() else ""
                if val and is_windows_drive_path(val):
                    _LOCALAPPDATA_CACHE = val
                    _save_env_cache(project_root, {"local_appdata": val})
                    return val
        except Exception:
            pass

    return None


def project_slug(project_root: Path) -> str:
    """Stable short hash for isolating multiple WSL clones on NTFS."""
    canonical = str(project_root.resolve()).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()[:12]


def _win_join(base: str, *parts: str) -> str:
    out = base.rstrip("\\/")
    for part in parts:
        cleaned = str(part).strip("\\/")
        if cleaned:
            out = f"{out}\\{cleaned}"
    return out


def resolve_wsl_windows_profiles_root(project_root: Path, configured_root: str = "") -> str:
    """Resolve the Windows-side profiles root directory for Chromium --user-data-dir."""
    cfg = configured_root.strip()
    if cfg:
        if is_windows_drive_path(cfg):
            return cfg.rstrip("\\")
        converted = wsl_to_windows_path(cfg)
        if converted and not is_unc_path(converted):
            return converted.rstrip("\\")
    else:
        converted = wsl_to_windows_path(project_root / "profiles")
        if converted and not is_unc_path(converted):
            return converted.rstrip("\\")

    local_appdata = get_windows_local_appdata(project_root)
    if local_appdata:
        return _win_join(local_appdata, "gemini-web-bridge-cli", "profiles", project_slug(project_root))

    fallback = wsl_to_windows_path(cfg or (project_root / "profiles"))
    return (fallback or str(project_root / "profiles")).rstrip("\\")


def resolve_wsl_windows_profile_dir(
    project_root: Path,
    profile_id: str,
    configured_root: str = "",
) -> str:
    """Return the exact Windows --user-data-dir path for a profile on WSL."""
    root = resolve_wsl_windows_profiles_root(project_root, configured_root)
    return _win_join(root, profile_id)


def resolve_wsl_windows_extension_dir(project_root: Path) -> Tuple[str, Optional[Path]]:
    """Resolve the Windows extension directory for --load-extension."""
    src_ext = project_root / "extension"
    converted = wsl_to_windows_path(src_ext)
    if converted and not is_unc_path(converted):
        return converted.rstrip("\\"), None

    local_appdata = get_windows_local_appdata(project_root)
    if local_appdata:
        win_mirror = _win_join(local_appdata, "gemini-web-bridge-cli", "extension", project_slug(project_root))
        wsl_mirror_str = windows_to_wsl_path(win_mirror)
        if wsl_mirror_str:
            return win_mirror, Path(wsl_mirror_str)

    return (converted or str(src_ext)).rstrip("\\"), None


def _scan_ext4_extension_manifest(src_ext: Path) -> Dict[str, List[int]]:
    """Scan project_root/extension on fast Linux ext4 and return {rel_posix: [size, mtime_ns]}."""
    manifest: Dict[str, List[int]] = {}
    for dirpath, _dirnames, filenames in os.walk(src_ext):
        rel_dir = Path(dirpath).relative_to(src_ext)
        for fname in filenames:
            fpath = Path(dirpath) / fname
            try:
                st = fpath.stat()
            except OSError:
                continue
            rel_key = (rel_dir / fname).as_posix()
            manifest[rel_key] = [st.st_size, st.st_mtime_ns]
    return manifest


def sync_wsl_extension_mirror(project_root: Path) -> str:
    """Ext4-manifest-accelerated NTFS mirror of project_root/extension.

    On WSL2, walking/stat-ing files over /mnt/c (9P) is 50-100x slower than ext4.
    By keeping the last-synced manifest on ext4 (logs/.wsl_ext_sync_manifest.json):
      - Unchanged case: 0 directory walks over 9P (1 existence check on manifest.json -> <1ms!).
      - Changed case: copies ONLY added/modified files and removes ONLY deleted files from the diff.
    """
    win_ext, wsl_mirror = resolve_wsl_windows_extension_dir(project_root)
    if wsl_mirror is None:
        return win_ext

    src_ext = (project_root / "extension").resolve()
    if not src_ext.is_dir():
        return win_ext

    current_manifest = _scan_ext4_extension_manifest(src_ext)
    manifest_file = project_root / "logs" / ".wsl_ext_sync_manifest.json"
    prev_manifest: Dict[str, List[int]] = {}
    prev_target = ""

    if manifest_file.is_file():
        try:
            saved = json.loads(manifest_file.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                prev_target = str(saved.get("target") or "")
                files_map = saved.get("files")
                if isinstance(files_map, dict):
                    prev_manifest = files_map
        except Exception:
            prev_manifest = {}

    mirror_key = str(wsl_mirror)
    # Ultra-fast path: ext4 manifest identical AND mirror root still exists on NTFS
    if prev_target == mirror_key and prev_manifest == current_manifest and (wsl_mirror / "manifest.json").is_file():
        return win_ext

    wsl_mirror.mkdir(parents=True, exist_ok=True)
    mirror_intact = (wsl_mirror / "manifest.json").is_file()
    full_sync = (prev_target != mirror_key) or (not prev_manifest) or (not mirror_intact)
    failed_keys: set[str] = set()

    if full_sync:
        # Full initial sync (still avoids copying identical files if mirror already populated)
        for rel_key, meta in current_manifest.items():
            src_file = src_ext / rel_key
            dst_file = wsl_mirror / rel_key
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            need_copy = True
            if dst_file.exists():
                try:
                    d_st = dst_file.stat()
                    if d_st.st_size == meta[0] and abs(d_st.st_mtime_ns - meta[1]) < 1_000_000_000:
                        need_copy = False
                except OSError:
                    pass
            if need_copy:
                try:
                    shutil.copy2(src_file, dst_file)
                except OSError:
                    try:
                        shutil.copyfile(src_file, dst_file)
                    except OSError:
                        failed_keys.add(rel_key)
        # Prune stale files on full sync
        for dirpath, _dirnames, filenames in os.walk(wsl_mirror, topdown=False):
            rel_dir = Path(dirpath).relative_to(wsl_mirror)
            for fname in filenames:
                rel_key = (rel_dir / fname).as_posix()
                if rel_key not in current_manifest:
                    try:
                        (Path(dirpath) / fname).unlink()
                    except OSError:
                        pass
            if rel_dir != Path("."):
                try:
                    if not any(Path(dirpath).iterdir()):
                        Path(dirpath).rmdir()
                except OSError:
                    pass
    else:
        # Delta-only sync: zero 9P walk!
        for rel_key, meta in current_manifest.items():
            if prev_manifest.get(rel_key) != meta:
                src_file = src_ext / rel_key
                dst_file = wsl_mirror / rel_key
                dst_file.parent.mkdir(parents=True, exist_ok=True)
                try:
                    shutil.copy2(src_file, dst_file)
                except OSError:
                    try:
                        shutil.copyfile(src_file, dst_file)
                    except OSError:
                        failed_keys.add(rel_key)
        for rel_key in set(prev_manifest.keys()) - set(current_manifest.keys()):
            stale_file = wsl_mirror / rel_key
            try:
                stale_file.unlink(missing_ok=True)
            except OSError:
                pass

    persisted_manifest = {k: v for k, v in current_manifest.items() if k not in failed_keys}
    try:
        manifest_file.parent.mkdir(parents=True, exist_ok=True)
        manifest_file.write_text(
            json.dumps({"target": mirror_key, "files": persisted_manifest}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    except OSError:
        pass

    return win_ext


def find_windows_browser_exe(pref: str = "auto", project_root: Optional[Path] = None) -> Optional[Tuple[str, str]]:
    """Locate Windows Microsoft Edge or Google Chrome from WSL (disk-cached)."""
    cache_key = f"browser_exe_{pref}"
    cached = _load_env_cache(project_root).get(cache_key)
    if isinstance(cached, list) and len(cached) == 2:
        wsl_p, win_p = str(cached[0]), str(cached[1])
        if wsl_p and Path(wsl_p).is_file():
            return wsl_p, win_p

    edge_win = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ]
    chrome_win = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    local_appdata = get_windows_local_appdata(project_root)
    if local_appdata:
        chrome_win.append(_win_join(local_appdata, "Google", "Chrome", "Application", "chrome.exe"))

    order = (chrome_win + edge_win) if pref == "chrome" else (edge_win + chrome_win)
    for win_p in order:
        wsl_p = windows_to_wsl_path(win_p)
        if wsl_p and Path(wsl_p).is_file():
            _save_env_cache(project_root, {cache_key: [wsl_p, win_p]})
            return wsl_p, win_p
    return None


# ---------------------------------------------------------------------------
# Zero-fork Linux /proc process identity & port discovery
# ---------------------------------------------------------------------------


def _get_pid_cmdline(pid: int) -> Optional[str]:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        if raw:
            parts = [p.decode("utf-8", errors="replace") for p in raw.split(b"\x00") if p]
            return " ".join(parts) if parts else None
    except OSError:
        pass
    try:
        proc = subprocess.run(
            ["ps", "-p", str(pid), "-o", "args="],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if proc.returncode == 0:
            out = (proc.stdout or "").strip()
            return out or None
    except Exception:
        pass
    return None


def _get_pid_cwd(pid: int) -> Optional[str]:
    try:
        return os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        return None


def _get_pid_env_map(pid: int) -> Dict[str, str]:
    env: Dict[str, str] = {}
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
        for entry in raw.split(b"\x00"):
            if b"=" in entry:
                k, v = entry.split(b"=", 1)
                env[k.decode("utf-8", errors="replace")] = v.decode("utf-8", errors="replace")
    except OSError:
        pass
    return env


def _is_bridge_server_cmdline(cmdline: str) -> bool:
    low = cmdline.lower()
    if "python" not in low:
        return False
    if re.search(r"(?:^|\s)-m\s+bridge\.server(?:\s|$)", cmdline):
        return True
    if re.search(r"(?:^|\s|/)bridge/server\.py(?:\s|$)", cmdline):
        return True
    return False


def _has_project_ownership(
    project_root: Path,
    *,
    cmdline: str,
    cwd: Optional[str],
    env_map: Optional[Dict[str, str]],
) -> bool:
    root_real = project_root.resolve()
    root_str = str(root_real)

    if cmdline.startswith(root_str + "/"):
        return True

    if cwd:
        try:
            if Path(cwd).resolve() == root_real:
                return True
        except Exception:
            pass

    if env_map:
        gbr = env_map.get("GEMINI_BRIDGE_ROOT", "").strip()
        if gbr:
            try:
                if Path(gbr).resolve() == root_real:
                    return True
            except Exception:
                if gbr == root_str:
                    return True

    return False


def is_project_bridge_process(
    pid: int,
    project_root: Path,
    *,
    cmdline: Optional[str] = None,
    cwd: Optional[str] = None,
    env_map: Optional[Dict[str, str]] = None,
) -> bool:
    """Return True ONLY when `pid` is verified as THIS project's bridge.server process."""
    actual_cmd = cmdline if cmdline is not None else _get_pid_cmdline(pid)
    if not actual_cmd:
        return False
    if not _is_bridge_server_cmdline(actual_cmd):
        return False
    actual_cwd = cwd if cwd is not None else _get_pid_cwd(pid)
    actual_env = env_map if env_map is not None else _get_pid_env_map(pid)
    return _has_project_ownership(
        project_root,
        cmdline=actual_cmd,
        cwd=actual_cwd,
        env_map=actual_env,
    )


def _pid_is_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    stat_path = Path(f"/proc/{pid}/stat")
    try:
        stat_txt = stat_path.read_text(encoding="utf-8", errors="ignore")
        rpar = stat_txt.rfind(")")
        if rpar != -1 and len(stat_txt) > rpar + 2:
            if stat_txt[rpar + 2] in ("Z", "X"):
                return False
    except OSError:
        pass
    return True


def _find_listening_inodes_from_proc(port: int) -> set[str]:
    """Zero-fork pure-Python scan of /proc/net/tcp & /proc/net/tcp6 for LISTEN socket inodes."""
    inodes: set[str] = set()
    hex_port = f"{port:04X}"
    for proc_file in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            lines = Path(proc_file).read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for line in lines[1:]:
            cols = line.split()
            if len(cols) < 10:
                continue
            # cols[1] = local_address (IP:HEXPORT), cols[3] = st (0A = TCP_LISTEN), cols[9] = inode
            if cols[3] != "0A":
                continue
            if cols[1].rsplit(":", 1)[-1].upper() == hex_port:
                inode = cols[9]
                if inode and inode != "0":
                    inodes.add(f"socket:[{inode}]")
    return inodes


def _find_pids_owning_inodes(target_inodes: set[str]) -> List[int]:
    if not target_inodes:
        return []
    pids: List[int] = []
    try:
        entries = os.listdir("/proc")
    except OSError:
        return []
    for name in entries:
        if not name.isdigit():
            continue
        fd_dir = f"/proc/{name}/fd"
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            continue
        for fd in fds:
            try:
                link = os.readlink(f"{fd_dir}/{fd}")
            except OSError:
                continue
            if link in target_inodes:
                p = int(name)
                if p not in pids:
                    pids.append(p)
                break
    return pids


def find_listening_pids_for_port(port: int) -> List[int]:
    """Find Linux PIDs listening on TCP `port` via zero-fork /proc/net/tcp (with ss/lsof fallback)."""
    inodes = _find_listening_inodes_from_proc(port)
    if inodes:
        pids = _find_pids_owning_inodes(inodes)
        if pids:
            return pids

    pids = []
    if shutil.which("ss"):
        try:
            proc = subprocess.run(
                ["ss", "-tlnp", f"sport = :{port}"],
                capture_output=True,
                text=True,
                timeout=4,
            )
            if proc.returncode == 0:
                for m in _SS_PID_RE.finditer(proc.stdout or ""):
                    p = int(m.group(1))
                    if p not in pids:
                        pids.append(p)
                if pids:
                    return pids
        except Exception:
            pass

    if shutil.which("lsof"):
        try:
            proc = subprocess.run(
                ["lsof", f"-tiTCP:{port}", "-sTCP:LISTEN"],
                capture_output=True,
                text=True,
                timeout=4,
            )
            if proc.returncode == 0:
                for line in (proc.stdout or "").splitlines():
                    s = line.strip()
                    if s.isdigit():
                        p = int(s)
                        if p not in pids:
                            pids.append(p)
        except Exception:
            pass
    return pids


# ---------------------------------------------------------------------------
# Persistent Resident Windows PowerShell Win32 Worker (100x+ speedup!)
# ---------------------------------------------------------------------------

_RESIDENT_WORKER_PS = r"""
$ErrorActionPreference = 'SilentlyContinue'
[Console]::InputEncoding = [System.Text.Encoding]::UTF8
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

Add-Type @"
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;
public class WinVis {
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
    public struct RECT { public int Left; public int Top; public int Right; public int Bottom; }
    public static void SetTaskbarVisible(IntPtr hWnd, bool showOnTaskbar) {
        const int GWL_EXSTYLE = -20;
        const long WS_EX_TOOLWINDOW = 0x00000080L;
        const long WS_EX_APPWINDOW = 0x00040000L;
        long ex = GetWindowLongPtr64(hWnd, GWL_EXSTYLE).ToInt64();
        if (showOnTaskbar) {
            ex = (ex & ~WS_EX_TOOLWINDOW) | WS_EX_APPWINDOW;
        } else {
            ex = (ex & ~WS_EX_APPWINDOW) | WS_EX_TOOLWINDOW;
        }
        ShowWindow(hWnd, 0);
        SetWindowLongPtr64(hWnd, GWL_EXSTYLE, new IntPtr(ex));
        ShowWindow(hWnd, showOnTaskbar ? 9 : 4);
    }
    public static bool RestoreFocus(long hwndVal) {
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
        try {
            if (fgTid != 0 && fgTid != myTid) attachedFg = AttachThreadInput(myTid, fgTid, true);
            if (targetTid != 0 && targetTid != myTid) attachedTarget = AttachThreadInput(myTid, targetTid, true);
            AllowSetForegroundWindow(-1);
            BringWindowToTop(target);
            SetForegroundWindow(target);
        } finally {
            if (attachedTarget) AttachThreadInput(myTid, targetTid, false);
            if (attachedFg) AttachThreadInput(myTid, fgTid, false);
        }
        return GetForegroundWindow() == target;
    }
    public static void ShowOnMonitor(IntPtr hWnd) {
        SetTaskbarVisible(hWnd, true);
        RECT cur;
        GetWindowRect(hWnd, out cur);
        RECT work;
        int x = 120, y = 60, w = 1280, h = 900;
        if (SystemParametersInfo(0x0030, 0, out work, 0) && work.Right > work.Left && work.Bottom > work.Top) {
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
        }
        SetWindowPos(hWnd, IntPtr.Zero, x, y, w, h, 0x0060);
        if (!RestoreFocus(hWnd.ToInt64())) {
            SetWindowPos(hWnd, new IntPtr(-1), 0, 0, 0, 0, 0x0043);
            SetWindowPos(hWnd, new IntPtr(-2), 0, 0, 0, 0, 0x0043);
            RestoreFocus(hWnd.ToInt64());
        }
    }
    public static List<IntPtr> FindForPids(HashSet<uint> pids) {
        var res = new List<IntPtr>();
        EnumWindows((hWnd, lp) => {
            uint pid;
            GetWindowThreadProcessId(hWnd, out pid);
            if (pids.Contains(pid) && GetWindow(hWnd, 4) == IntPtr.Zero && GetWindowTextLength(hWnd) > 0) {
                var cls = new StringBuilder(128);
                GetClassName(hWnd, cls, cls.Capacity);
                if (!string.Equals(cls.ToString(), "Chrome_WidgetWin_1", StringComparison.Ordinal)) {
                    return true;
                }
                const int GWL_STYLE = -16;
                const long WS_CAPTION = 0x00C00000L;
                if ((GetWindowLongPtr64(hWnd, GWL_STYLE).ToInt64() & WS_CAPTION) != WS_CAPTION) {
                    return true;
                }
                var title = new StringBuilder(256);
                GetWindowText(hWnd, title, title.Capacity);
                var titleStr = title.ToString();
                if (titleStr.IndexOf("UIProxy", StringComparison.OrdinalIgnoreCase) >= 0 ||
                    titleStr.IndexOf("Default IME", StringComparison.OrdinalIgnoreCase) >= 0 ||
                    titleStr.IndexOf("MSCTFIME", StringComparison.OrdinalIgnoreCase) >= 0) {
                    return true;
                }
                res.Add(hWnd);
            }
            return true;
        }, IntPtr.Zero);
        return res;
    }
}
"@

function Quote-Arg {
    param([string]$a)
    $s = [regex]::Replace($a, '(\*)"', '$1$1\"')
    $s = [regex]::Replace($s, '(\+)$', '$1$1')
    return '"' + $s + '"'
}

function Get-BrowserMainPids {
    param([string]$ProfileDir, [string]$ProfilesRoot)
    $pids = New-Object 'System.Collections.Generic.List[int]'
    # Stop, not SilentlyContinue: a failed CIM query must throw so the caller
    # returns ok:false instead of an empty PID list that looks like "no browser".
    $procs = @(Get-CimInstance Win32_Process -Filter "Name='msedge.exe' OR Name='chrome.exe'" -ErrorAction Stop)
    if ($ProfileDir) {
        $targetRe = [regex]::Escape($ProfileDir.TrimEnd('\')) + '(?=["\s]|$)'
        foreach ($p in $procs) {
            if ($p.CommandLine -and ($p.CommandLine -imatch $targetRe) -and $p.CommandLine -notlike '*--type=*') {
                $pids.Add([int]$p.ProcessId)
            }
        }
    } elseif ($ProfilesRoot) {
        $prefix = $ProfilesRoot.TrimEnd('\') + '\'
        foreach ($p in $procs) {
            if ($p.CommandLine -and ($p.CommandLine.IndexOf($prefix, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) -and $p.CommandLine -notlike '*--type=*') {
                $pids.Add([int]$p.ProcessId)
            }
        }
    }
    return $pids
}

[Console]::Out.WriteLine('{"ready":true}')
[Console]::Out.Flush()

while ($null -ne ($line = [Console]::In.ReadLine())) {
    if ([string]::IsNullOrWhiteSpace($line)) { continue }
    try {
        $req = $line | ConvertFrom-Json
        $op = [string]$req.op
        if ($op -eq 'ping') {
            $resp = @{ ok = $true }
        } elseif ($op -eq 'quit') {
            break
        } elseif ($op -eq 'find_browser_pids') {
            $pdir = if ($req.profile_dir) { [string]$req.profile_dir } else { '' }
            $proot = if ($req.profiles_root) { [string]$req.profiles_root } else { '' }
            $pids = @(Get-BrowserMainPids -ProfileDir $pdir -ProfilesRoot $proot)
            $resp = @{ ok = $true; pids = $pids }
        } elseif ($op -eq 'visibility') {
            $pdir = [string]$req.profile_dir
            $act = [string]$req.action
            $pidList = Get-BrowserMainPids -ProfileDir $pdir -ProfilesRoot ''
            $pidSet = New-Object 'System.Collections.Generic.HashSet[uint32]'
            foreach ($id in $pidList) { [void]$pidSet.Add([uint32]$id) }
            $wins = [WinVis]::FindForPids($pidSet)
            $shouldHide = ($act -eq 'hide')
            if ($act -eq 'toggle') {
                $anyOnScreen = $false
                foreach ($h in $wins) {
                    $r = New-Object WinVis+RECT
                    [void][WinVis]::GetWindowRect($h, [ref]$r)
                    $isOffScreen = (($r.Left -lt -2000) -and ($r.Top -lt -2000)) -or ($r.Left -le -10000) -or ($r.Top -le -10000)
                    if ((-not $isOffScreen) -and (-not [WinVis]::IsIconic($h)) -and [WinVis]::IsWindowVisible($h)) {
                        $anyOnScreen = $true
                        break
                    }
                }
                $shouldHide = $anyOnScreen
            }
            $hiddenNow = $false
            foreach ($h in $wins) {
                if ($shouldHide) {
                    [WinVis]::SetTaskbarVisible($h, $false)
                    [void][WinVis]::SetWindowPos($h, [IntPtr](1), -2400, -2400, 1280, 900, 0x0010)
                    $hiddenNow = $true
                } else {
                    [WinVis]::ShowOnMonitor($h)
                    $hiddenNow = $false
                }
            }
            $resp = @{
                ok = ($wins.Count -gt 0)
                windows = $wins.Count
                hidden = $hiddenNow
                error = if ($wins.Count -gt 0) { '' } else { 'No matching Gemini browser window found.' }
            }
        } elseif ($op -eq 'launch_browser') {
            $exe = [string]$req.exe
            $base = [System.IO.Path]::GetFileName($exe).ToLowerInvariant()
            if ($base -ne 'msedge.exe' -and $base -ne 'chrome.exe') {
                throw "Only msedge.exe or chrome.exe may be launched"
            }
            $pdir = [string]$req.profile_dir
            $winStyle = if ($req.window_style) { [string]$req.window_style } else { 'Normal' }
            if ($winStyle -notin @('Normal','Minimized','Maximized','Hidden')) { $winStyle = 'Normal' }
            $argsList = @()
            foreach ($a in $req.args) { $argsList += [string]$a }
            if ($pdir) {
                New-Item -ItemType Directory -Force -Path $pdir | Out-Null
            }
            $quotedArgs = @()
            foreach ($a in $argsList) { $quotedArgs += Quote-Arg $a }
            Start-Process -FilePath $exe -ArgumentList $quotedArgs -WindowStyle $winStyle | Out-Null
            $resp = @{ ok = $true }
        } elseif ($op -eq 'stop_browsers') {
            $pdir = if ($req.profile_dir) { [string]$req.profile_dir } else { '' }
            $proot = if ($req.profiles_root) { [string]$req.profiles_root } else { '' }
            $pidList = Get-BrowserMainPids -ProfileDir $pdir -ProfilesRoot $proot
            $closed = @()
            foreach ($id in $pidList) {
                $p = Get-Process -Id $id -ErrorAction SilentlyContinue
                if ($p) {
                    $p.CloseMainWindow() | Out-Null
                    $closed += [int]$id
                }
            }
            if ($closed.Count -gt 0) {
                Start-Sleep -Milliseconds 900
                foreach ($id in $closed) {
                    $still = Get-Process -Id $id -ErrorAction SilentlyContinue
                    if ($still) { Stop-Process -Id $id -Force -ErrorAction SilentlyContinue }
                }
            }
            $resp = @{ ok = $true; pids = $closed }
        } elseif ($op -eq 'open_path') {
            $target = [string]$req.path
            Start-Process -FilePath $target | Out-Null
            $resp = @{ ok = $true }
        } elseif ($op -eq 'get_foreground_hwnd') {
            $fg = [WinVis]::GetForegroundWindow().ToInt64()
            $resp = @{ ok = $true; hwnd = $fg }
        } elseif ($op -eq 'restore_focus') {
            $targetHwnd = if ($req.hwnd) { [int64]$req.hwnd } else { 0 }
            $okFocus = [WinVis]::RestoreFocus($targetHwnd)
            $resp = @{ ok = $true; restored = $okFocus }
        } else {
            $resp = @{ ok = $false; error = "Unknown op: $op" }
        }
    } catch {
        $resp = @{ ok = $false; error = $_.Exception.Message }
    }
    [Console]::Out.WriteLine(($resp | ConvertTo-Json -Compress))
    [Console]::Out.Flush()
}
"""


def find_native_win_helper_exe(project_root: Optional[Path] = None) -> Optional[str]:
    """Locate (and stage to NTFS when on WSL ext4) the native Go Windows helper binary."""
    root = project_root or Path(__file__).resolve().parent.parent
    src = root / "win-helper" / "bin" / "gwb-win-helper.exe"
    if not src.is_file():
        return None
    # On WSL, executing a PE binary directly from /mnt/<drive> avoids 9P UNC path warnings.
    if str(src.resolve()).startswith("/mnt/"):
        return str(src.resolve())
    local_appdata = get_windows_local_appdata(root)
    if local_appdata:
        win_dir = _win_join(local_appdata, "gemini-web-bridge-cli", "bin")
        wsl_dir_str = windows_to_wsl_path(win_dir)
        if wsl_dir_str:
            try:
                dst_dir = Path(wsl_dir_str)
                dst_dir.mkdir(parents=True, exist_ok=True)
                s_st = src.stat()
                dst = dst_dir / f"gwb-win-helper-{s_st.st_size}-{int(s_st.st_mtime)}.exe"
                if not dst.is_file() or dst.stat().st_size != s_st.st_size:
                    tmp_dst = dst_dir / f".gwb-win-helper-{os.getpid()}-{int(time.time() * 1000)}.tmp"
                    try:
                        shutil.copyfile(src, tmp_dst)
                        try:
                            os.chmod(tmp_dst, 0o755)
                        except OSError:
                            pass
                        os.replace(tmp_dst, dst)
                    except OSError:
                        try:
                            tmp_dst.unlink(missing_ok=True)
                        except OSError:
                            pass
                        if not dst.is_file() or dst.stat().st_size != s_st.st_size:
                            raise
                    # Best-effort cleanup of older unlocked staged binaries
                    for old in dst_dir.glob("gwb-win-helper*.exe"):
                        if old != dst:
                            try:
                                old.unlink()
                            except OSError:
                                pass
                return str(dst)
            except OSError:
                pass
    return str(src.resolve())


class WSLWinWorker:
    """Persistent resident Windows PowerShell worker for ultra-low-latency Win32 interop from WSL.

    Eliminates per-call PowerShell startup + C# Add-Type compilation (~2,500ms -> ~15ms).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen[bytes]] = None
        self._ready = False
        self._backend: str = ""
        self._stdout_buf = bytearray()

    @property
    def backend(self) -> str:
        return self._backend

    def is_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None and self._ready

    def _readline_with_timeout(self, proc: subprocess.Popen[bytes], timeout_s: float) -> Optional[str]:
        stream = proc.stdout
        if stream is None:
            return None
        if b"\n" in self._stdout_buf:
            line_bytes, rest = self._stdout_buf.split(b"\n", 1)
            self._stdout_buf = bytearray(rest)
            return line_bytes.decode("utf-8", errors="replace")

        if os.name == "nt":
            raw = stream.readline()
            return raw.decode("utf-8", errors="replace") if raw else None

        try:
            fd = stream.fileno()
        except Exception:
            raw = stream.readline()
            return raw.decode("utf-8", errors="replace") if raw else None

        deadline = time.monotonic() + max(0.05, float(timeout_s))
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            ready, _, _ = select.select([fd], [], [], remaining)
            if not ready:
                return None
            chunk = os.read(fd, 4096)
            if not chunk:
                if self._stdout_buf:
                    tail = bytes(self._stdout_buf).decode("utf-8", errors="replace")
                    self._stdout_buf.clear()
                    return tail
                return None
            self._stdout_buf.extend(chunk)
            if b"\n" in self._stdout_buf:
                line_bytes, rest = self._stdout_buf.split(b"\n", 1)
                self._stdout_buf = bytearray(rest)
                return line_bytes.decode("utf-8", errors="replace")

    def _try_spawn_worker(self, cmd: List[str], *, cwd: Optional[str], start_timeout_s: float, backend_name: str) -> bool:
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
            )
            ready_line = self._readline_with_timeout(proc, start_timeout_s)
            if ready_line and '"ready":true' in ready_line.replace(" ", ""):
                self._proc = proc
                self._ready = True
                self._backend = backend_name
                return True
            self._terminate_proc(proc)
        except Exception:
            pass
        self._stdout_buf.clear()
        return False

    def _start_locked(self, start_timeout_s: float = 15.0) -> bool:
        if self._proc is not None and self._proc.poll() is None and self._ready:
            return True
        self._stop_locked()
        cwd = "/mnt/c" if Path("/mnt/c").is_dir() else None

        # 1) Fast path: native zero-dependency Go Windows helper (~1ms startup, zero PowerShell/C#)
        native_exe = find_native_win_helper_exe()
        if native_exe and self._try_spawn_worker([native_exe], cwd=cwd, start_timeout_s=min(start_timeout_s, 5.0), backend_name="native-go"):
            return True

        # 2) Fallback: resident PowerShell Win32 worker
        ps_exe = find_powershell_exe()
        if not ps_exe:
            return False
        encoded = base64.b64encode(_RESIDENT_WORKER_PS.encode("utf-16-le")).decode("ascii")
        return self._try_spawn_worker(
            [ps_exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded],
            cwd=cwd,
            start_timeout_s=start_timeout_s,
            backend_name="powershell",
        )

    @staticmethod
    def _terminate_proc(proc: subprocess.Popen[bytes]) -> None:
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=1.0)
                except Exception:
                    proc.kill()
                    try:
                        proc.wait(timeout=1.0)
                    except Exception:
                        pass
        except Exception:
            pass
        for stream in (proc.stdin, proc.stdout):
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass

    def _stop_locked(self) -> None:
        self._ready = False
        self._backend = ""
        self._stdout_buf.clear()
        if self._proc is not None:
            proc = self._proc
            self._proc = None
            try:
                if proc.stdin and proc.poll() is None:
                    proc.stdin.write(b'{"op":"quit"}\n')
                    proc.stdin.flush()
                    proc.wait(timeout=1.0)
            except Exception:
                pass
            self._terminate_proc(proc)

    def warm_up_async(self) -> None:
        """Pre-warm the PowerShell worker + WinVis C# compilation in a background daemon thread."""
        if not is_wsl():
            return
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return

        def _bg() -> None:
            with self._lock:
                self._start_locked()

        threading.Thread(target=_bg, name="gwb-wsl-win-worker", daemon=True).start()

    def request(self, payload: Dict[str, Any], timeout_s: float = 12.0) -> Optional[Dict[str, Any]]:
        """Send a JSON RPC command to the resident PowerShell worker and return its JSON response."""
        with self._lock:
            for attempt in range(2):
                if not self._start_locked(start_timeout_s=max(timeout_s, 15.0)):
                    return None
                proc = self._proc
                if proc is None or proc.stdin is None or proc.stdout is None:
                    return None
                wrote = False
                try:
                    wire = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
                    proc.stdin.write(wire)
                    proc.stdin.flush()
                    wrote = True
                    line = self._readline_with_timeout(proc, timeout_s)
                    if not line:
                        self._stop_locked()
                        if str(payload.get("op") or "") in {"launch_browser", "open_path"}:
                            return None
                        continue
                    data = json.loads(line)
                    if isinstance(data, dict):
                        return data
                except Exception:
                    self._stop_locked()
                    if wrote and str(payload.get("op") or "") in {"launch_browser", "open_path"}:
                        return None
                    if attempt == 0:
                        continue
            return None

    def shutdown(self) -> None:
        with self._lock:
            self._stop_locked()


_GLOBAL_WIN_WORKER = WSLWinWorker()
atexit.register(_GLOBAL_WIN_WORKER.shutdown)


def get_win_worker() -> WSLWinWorker:
    return _GLOBAL_WIN_WORKER


def get_wsl_foreground_hwnd(timeout_s: float = 3.0) -> int:
    """Return the current Windows foreground window HWND (0 if unavailable)."""
    resp = _GLOBAL_WIN_WORKER.request({"op": "get_foreground_hwnd"}, timeout_s=timeout_s)
    if isinstance(resp, dict) and resp.get("ok"):
        try:
            return int(resp.get("hwnd") or 0)
        except Exception:
            return 0
    return 0


def restore_wsl_foreground_hwnd(hwnd: int, timeout_s: float = 3.0) -> bool:
    """Restore Windows foreground keyboard focus to a previously captured HWND."""
    if not hwnd or hwnd <= 0:
        return False
    resp = _GLOBAL_WIN_WORKER.request({"op": "restore_focus", "hwnd": int(hwnd)}, timeout_s=timeout_s)
    return bool(isinstance(resp, dict) and resp.get("ok") and resp.get("restored"))


def control_wsl_browser_visibility(profile_dir: str, action: str) -> Dict[str, Any]:
    """Hide/show/toggle Windows browser window using the persistent resident worker (~15ms)."""
    resp = _GLOBAL_WIN_WORKER.request({"op": "visibility", "profile_dir": profile_dir, "action": action})
    if resp is not None:
        return {
            "ok": bool(resp.get("ok")),
            "windows": int(resp.get("windows") or 0),
            "hidden": bool(resp.get("hidden")),
            "error": str(resp.get("error") or ""),
        }
    return {
        "ok": False,
        "windows": 0,
        "hidden": False,
        "error": "未找到 Windows powershell.exe（请确认 WSL 已启用 Windows Interop）。(Windows powershell.exe not found; ensure WSL interop is enabled.)",
    }


# ---------------------------------------------------------------------------
# One-shot Windows-host helpers (used by standalone CLI subcommands)
# ---------------------------------------------------------------------------


def _run_win_powershell(ps_code: str, timeout_s: int = 12) -> Optional[subprocess.CompletedProcess[str]]:
    ps_exe = find_powershell_exe()
    if not ps_exe:
        return None
    encoded = base64.b64encode(ps_code.encode("utf-16-le")).decode("ascii")
    return subprocess.run(
        [ps_exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded],
        cwd="/mnt/c" if Path("/mnt/c").is_dir() else None,
        capture_output=True,
        text=True,
        timeout=timeout_s,
    )


def find_wsl_windows_browser_pids(
    *,
    profile_dir: Optional[str] = None,
    profiles_root: Optional[str] = None,
) -> Optional[List[int]]:
    """Query Windows host Edge/Chrome main PIDs matching the target profile scope.

    ``[]`` means the query succeeded and found nothing. ``None`` means the query failed,
    which must not be treated as "no browser is running".
    """
    if _GLOBAL_WIN_WORKER.is_running():
        resp = _GLOBAL_WIN_WORKER.request(
            {
                "op": "find_browser_pids",
                "profile_dir": profile_dir or "",
                "profiles_root": profiles_root or "",
            }
        )
        if resp and resp.get("ok") and "pids" in resp:
            return [int(p) for p in (resp.get("pids") or [])]

    if profile_dir:
        escaped = profile_dir.rstrip("\\").replace("'", "''")
        match_expr = f"$targetRe = [regex]::Escape('{escaped}') + '(?=[\"\\s]|$)'\n"
        filter_cond = "($_.CommandLine -imatch $targetRe)"
    elif profiles_root:
        escaped = profiles_root.rstrip("\\").replace("'", "''")
        match_expr = f"$targetPrefix = '{escaped}\\'\n"
        filter_cond = "($_.CommandLine.IndexOf($targetPrefix, [System.StringComparison]::OrdinalIgnoreCase) -ge 0)"
    else:
        return None

    ps_code = (
        "$ErrorActionPreference = 'Stop'\n"
        + match_expr
        + "Get-CimInstance Win32_Process -Filter \"Name='msedge.exe' OR Name='chrome.exe'\" -ErrorAction Stop | Where-Object {\n"
        + f"    $_.CommandLine -and {filter_cond} -and $_.CommandLine -notlike '*--type=*'\n"
        + "} | ForEach-Object { Write-Output $_.ProcessId }\n"
    )
    try:
        proc = _run_win_powershell(ps_code, timeout_s=10)
    except Exception:
        return None
    if not proc or proc.returncode != 0:
        return None
    pids: List[int] = []
    for line in (proc.stdout or "").splitlines():
        s = line.strip()
        if s.isdigit():
            p = int(s)
            if p not in pids:
                pids.append(p)
    return pids


def stop_wsl_windows_browsers(profiles_root: str) -> List[int]:
    """Gracefully close ONLY Windows Edge/Chrome instances whose --user-data-dir is under profiles_root."""
    # 空路径绝不允许继续执行，否则 $targetPrefix='\' 会误杀宿主机所有 Chrome/Edge 进程
    cleaned_root = (profiles_root or "").strip().rstrip("\\/")
    if not cleaned_root:
        return []
    if _GLOBAL_WIN_WORKER.is_running():
        resp = _GLOBAL_WIN_WORKER.request({"op": "stop_browsers", "profiles_root": cleaned_root})
        if resp and resp.get("ok"):
            return [int(p) for p in (resp.get("pids") or [])]

    escaped = cleaned_root.replace("/", "\\").replace("'", "''")
    ps_code = f"""
$ErrorActionPreference = 'SilentlyContinue'
$targetPrefix = '{escaped}\\'
$closed = @()
Get-CimInstance Win32_Process -Filter "Name='msedge.exe' OR Name='chrome.exe'" | Where-Object {{
    $_.CommandLine -and ($_.CommandLine.IndexOf($targetPrefix, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) -and $_.CommandLine -notlike '*--type=*'
}} | ForEach-Object {{
    $p = Get-Process -Id $_.ProcessId -ErrorAction SilentlyContinue
    if ($p) {{
        $p.CloseMainWindow() | Out-Null
        $closed += $_.ProcessId
    }}
}}
if ($closed.Count -gt 0) {{
    Start-Sleep -Milliseconds 900
    foreach ($pidVal in $closed) {{
        $still = Get-Process -Id $pidVal -ErrorAction SilentlyContinue
        if ($still) {{ Stop-Process -Id $pidVal -Force -ErrorAction SilentlyContinue }}
    }}
    Write-Output ($closed -join ' ')
}}
"""
    try:
        proc = _run_win_powershell(ps_code, timeout_s=15)
    except Exception:
        return []
    if not proc or proc.returncode != 0:
        return []
    pids: List[int] = []
    for tok in (proc.stdout or "").split():
        if tok.isdigit():
            pids.append(int(tok))
    return pids


def stop_wsl_windows_browsers_by_dir(profile_dir: str) -> List[int]:
    """Gracefully close ONLY the browser instance whose --user-data-dir is exactly profile_dir.

    Used so an account switch closes the previous account without touching the Companion
    mini-window, which lives under the same profiles root.
    """
    cleaned = (profile_dir or "").strip().rstrip("\\/")
    if not cleaned:
        return []
    if _GLOBAL_WIN_WORKER.is_running():
        resp = _GLOBAL_WIN_WORKER.request({"op": "stop_browsers", "profile_dir": cleaned})
        if resp and resp.get("ok"):
            return [int(p) for p in (resp.get("pids") or [])]

    escaped = cleaned.replace("'", "''")
    ps_code = f"""
$ErrorActionPreference = 'SilentlyContinue'
$targetRe = [regex]::Escape('{escaped}') + '(?=["\\s]|$)'
$closed = @()
Get-CimInstance Win32_Process -Filter "Name='msedge.exe' OR Name='chrome.exe'" | Where-Object {{
    $_.CommandLine -and ($_.CommandLine -imatch $targetRe) -and $_.CommandLine -notlike '*--type=*'
}} | ForEach-Object {{
    $p = Get-Process -Id $_.ProcessId -ErrorAction SilentlyContinue
    if ($p) {{
        $p.CloseMainWindow() | Out-Null
        $closed += $_.ProcessId
    }}
}}
if ($closed.Count -gt 0) {{
    Start-Sleep -Milliseconds 900
    foreach ($pidVal in $closed) {{
        $still = Get-Process -Id $pidVal -ErrorAction SilentlyContinue
        if ($still) {{ Stop-Process -Id $pidVal -Force -ErrorAction SilentlyContinue }}
    }}
    Write-Output ($closed -join ' ')
}}
"""
    try:
        proc = _run_win_powershell(ps_code, timeout_s=15)
    except Exception:
        return []
    if not proc or proc.returncode != 0:
        return []
    pids: List[int] = []
    for tok in (proc.stdout or "").split():
        if tok.isdigit():
            pids.append(int(tok))
    return pids


# ---------------------------------------------------------------------------
# CLI entrypoint for scripts/wsl/*.sh
# ---------------------------------------------------------------------------


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="WSL interop & process safety helper for gemini-web-bridge-cli")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_verify = sub.add_parser("verify-bridge-pid")
    p_verify.add_argument("--root", required=True)
    p_verify.add_argument("--pid", required=True, type=int)

    p_port = sub.add_parser("find-port-pids")
    p_port.add_argument("--port", required=True, type=int)

    p_paths = sub.add_parser("resolve-paths")
    p_paths.add_argument("--root", required=True)
    p_paths.add_argument("--profile", default="default")
    p_paths.add_argument("--profiles-root", default="")

    p_sync = sub.add_parser("sync-extension")
    p_sync.add_argument("--root", required=True)

    p_exe = sub.add_parser("find-browser-exe")
    p_exe.add_argument("--browser", default="auto", choices=("auto", "edge", "chrome"))
    p_exe.add_argument("--root", default="")

    p_find = sub.add_parser("find-browser-pids")
    p_find.add_argument("--profile-dir", default="")
    p_find.add_argument("--profiles-root", default="")

    p_stop = sub.add_parser("stop-browsers")
    p_stop.add_argument("--profiles-root", required=True)

    sub.add_parser("find-powershell")

    args = parser.parse_args(argv)

    if args.cmd == "verify-bridge-pid":
        if not _pid_is_alive(args.pid):
            return 1
        if is_project_bridge_process(args.pid, Path(args.root)):
            return 0
        return 2

    if args.cmd == "find-port-pids":
        pids = find_listening_pids_for_port(args.port)
        if pids:
            print(" ".join(str(p) for p in pids))
        return 0

    if args.cmd == "resolve-paths":
        root = Path(args.root)
        win_profiles_root = resolve_wsl_windows_profiles_root(root, args.profiles_root)
        win_profile_dir = _win_join(win_profiles_root, args.profile)
        win_ext_dir, wsl_ext_mirror = resolve_wsl_windows_extension_dir(root)
        wsl_profile_dir = windows_to_wsl_path(win_profile_dir) or ""
        print(
            json.dumps(
                {
                    "win_profiles_root": win_profiles_root,
                    "win_profile_dir": win_profile_dir,
                    "wsl_profile_dir": wsl_profile_dir,
                    "win_ext_dir": win_ext_dir,
                    "wsl_ext_mirror": str(wsl_ext_mirror) if wsl_ext_mirror else "",
                },
                ensure_ascii=False,
            )
        )
        return 0

    if args.cmd == "sync-extension":
        print(sync_wsl_extension_mirror(Path(args.root)))
        return 0

    if args.cmd == "find-browser-exe":
        root_p = Path(args.root) if args.root else None
        found = find_windows_browser_exe(args.browser, project_root=root_p)
        if not found:
            return 1
        print(found[1])
        return 0

    if args.cmd == "find-browser-pids":
        pids = find_wsl_windows_browser_pids(
            profile_dir=args.profile_dir or None,
            profiles_root=args.profiles_root or None,
        )
        if pids is None:
            return 1
        if pids:
            print(" ".join(str(p) for p in pids))
        return 0

    if args.cmd == "stop-browsers":
        pids = stop_wsl_windows_browsers(args.profiles_root)
        if pids:
            print(" ".join(str(p) for p in pids))
        return 0

    if args.cmd == "find-powershell":
        ps = find_powershell_exe()
        if not ps:
            return 1
        print(ps)
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env bash
# One-click portable installer for Gemini Web Local Bridge CLI (macOS & WSL).
# Automatically detects macOS vs WSL (WSL1/WSL2):
#   - Creates local venv, installs dependencies, initializes config.json from config.example.json
#   - On macOS: clears Gatekeeper quarantine flags and optionally creates ~/Desktop/Gemini-Web-CLI.command
#   - On WSL: configures scripts/wsl/*.sh, verifies Windows interop, syncs NTFS extension mirror if needed,
#             and optionally creates a Windows Desktop launcher (Gemini-Web-CLI.cmd)

set -euo pipefail

if [[ "$(uname -s)" == "Darwin" ]]; then
  export PATH="/opt/homebrew/bin:/usr/local/bin:${PATH:-/usr/bin:/bin:/usr/sbin:/sbin}"
fi

CREATE_DESKTOP_SHORTCUT=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --create-desktop-shortcut)
      CREATE_DESKTOP_SHORTCUT=1
      shift
      ;;
    *)
      echo "[Install] Unknown argument: $1" >&2
      echo "Usage: ./install.sh [--create-desktop-shortcut]" >&2
      exit 2
      ;;
  esac
done

IS_MACOS=0
IS_WSL=0
if [[ "$(uname -s)" == "Darwin" ]]; then
  IS_MACOS=1
elif [[ -n "${WSL_DISTRO_NAME:-}" || -n "${WSL_INTEROP:-}" ]] || grep -qiE "microsoft|wsl" /proc/version 2>/dev/null; then
  IS_WSL=1
fi

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="$ROOT/venv"
VENV_PYTHON="$VENV_DIR/bin/python"
CONFIG_PATH="$ROOT/config.json"
EXAMPLE_CONFIG_PATH="$ROOT/config.example.json"

echo "[Install] Project root: $ROOT"
if [[ "$IS_WSL" -eq 1 ]]; then
  echo "[Install] Detected platform: WSL (${WSL_DISTRO_NAME:-Linux})"
elif [[ "$IS_MACOS" -eq 1 ]]; then
  echo "[Install] Detected platform: macOS"
else
  echo "[Install] Detected platform: $(uname -s)"
fi

if ! command -v python3 >/dev/null 2>&1; then
  if [[ "$IS_WSL" -eq 1 ]]; then
    echo "[Install] Error: python3 not found. Install Python 3.10+ (e.g., 'sudo apt update && sudo apt install -y python3 python3-venv python3-pip curl')." >&2
  else
    echo "[Install] Error: python3 not found. Please install Python 3.10+ (e.g., via https://www.python.org/ or 'brew install python')." >&2
  fi
  exit 1
fi

if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
  PY_VER="$(python3 -c 'import sys; print(".".join(map(str, sys.version_info[:3])))')"
  echo "[Install] Error: Python 3.10+ is required, but found Python $PY_VER." >&2
  exit 1
fi

if [[ ! -x "$VENV_PYTHON" ]]; then
  echo "[Install] Creating Python virtual environment in $VENV_DIR..."
  if ! python3 -m venv "$VENV_DIR"; then
    if [[ "$IS_WSL" -eq 1 ]]; then
      echo "[Install] Error: Failed to create venv. On Ubuntu/Debian WSL, run: sudo apt update && sudo apt install -y python3-venv" >&2
    fi
    exit 1
  fi
fi

echo "[Install] Upgrading pip and installing dependencies from requirements.txt..."
"$VENV_PYTHON" -m pip install --upgrade pip >/dev/null
"$VENV_PYTHON" -m pip install -r "$ROOT/requirements.txt"

if [[ ! -f "$CONFIG_PATH" && -f "$EXAMPLE_CONFIG_PATH" ]]; then
  cp "$EXAMPLE_CONFIG_PATH" "$CONFIG_PATH"
  echo "[Install] Created config.json from config.example.json"
fi

chmod +x "$ROOT/install.sh" "$ROOT"/scripts/mac/*.sh "$ROOT"/scripts/wsl/*.sh "$ROOT/启动-Gemini网页CLI.command" "$ROOT/停止全部.command" 2>/dev/null || true

if [[ "$IS_MACOS" -eq 1 ]]; then
  # Best-effort clear Gatekeeper quarantine flag so Finder double-click works smoothly
  if command -v xattr >/dev/null 2>&1; then
    xattr -d com.apple.quarantine "$ROOT/install.sh" "$ROOT"/scripts/mac/*.sh "$ROOT/启动-Gemini网页CLI.command" "$ROOT/停止全部.command" 2>/dev/null || true
  fi

  if [[ "$CREATE_DESKTOP_SHORTCUT" -eq 1 ]]; then
    DESKTOP_DIR="$HOME/Desktop"
    mkdir -p "$DESKTOP_DIR"
    SHORTCUT_PATH="$DESKTOP_DIR/Gemini-Web-CLI.command"
    {
      printf '#!/usr/bin/env bash\n'
      printf 'export PATH="/opt/homebrew/bin:/usr/local/bin:${PATH:-/usr/bin:/bin:/usr/sbin:/sbin}"\n'
      printf 'cd %q\n' "$ROOT"
      printf 'exec bash "./scripts/mac/launch-all.sh" "$@"\n'
    } >"$SHORTCUT_PATH"
    chmod +x "$SHORTCUT_PATH"
    if command -v xattr >/dev/null 2>&1; then
      xattr -d com.apple.quarantine "$SHORTCUT_PATH" 2>/dev/null || true
    fi
    echo "[Install] Created Desktop shortcut: $SHORTCUT_PATH"
  fi

  echo ""
  echo "[Install] Done! Next steps (macOS):"
  echo "  1. Start via './scripts/mac/launch-all.sh' or double-click '启动-Gemini网页CLI.command' in Finder."
  echo "  2. On first run, type '/browser' in the CLI to bring up the dedicated Edge/Chrome window,"
  echo "     sign into https://gemini.google.com/app, and load the unpacked extension at:"
  echo "     $ROOT/extension"
  echo "     (Edge: edge://extensions -> Developer Mode -> Load unpacked; Chrome 137+: chrome://extensions)"
  echo "  3. Type '/browser' again to hide the browser window in the background (Dock icon stays visible on macOS)."
  echo "  4. Note on '/browser' hide/show on macOS:"
  echo "     Grant Accessibility & Automation (System Events) permissions if prompted:"
  echo "     System Settings -> Privacy & Security -> Accessibility / Automation."
  exit 0
fi

if [[ "$IS_WSL" -eq 1 ]]; then
  if ! command -v curl >/dev/null 2>&1; then
    echo "[Install] Warning: 'curl' not found. Install it via: sudo apt install -y curl" >&2
  fi

  WIN_EXT_DIR="$(PYTHONPATH="$ROOT" "$VENV_PYTHON" -m bridge.wsl_proc sync-extension --root "$ROOT" 2>/dev/null || echo "$ROOT/extension")"

  if [[ "$CREATE_DESKTOP_SHORTCUT" -eq 1 ]]; then
    DISTRO_NAME="${WSL_DISTRO_NAME:-}"
    WIN_DESKTOP_WSL="$(PYTHONPATH="$ROOT" "$VENV_PYTHON" - <<'PY'
import pathlib, subprocess
from bridge import wsl_proc
ps_exe = wsl_proc.find_powershell_exe()
if not ps_exe:
    raise SystemExit(0)
cwd = "/mnt/c" if pathlib.Path("/mnt/c").is_dir() else None
proc = subprocess.run(
    [ps_exe, "-NoProfile", "-Command", "[Environment]::GetFolderPath('Desktop')"],
    cwd=cwd,
    capture_output=True,
    text=True,
    timeout=8,
)
win_desktop = (proc.stdout or "").strip().splitlines()[-1].strip() if proc.returncode == 0 and (proc.stdout or "").strip() else ""
wsl_desktop = wsl_proc.windows_to_wsl_path(win_desktop) if win_desktop else ""
if wsl_desktop:
    print(wsl_desktop)
PY
)"
    if [[ -n "$WIN_DESKTOP_WSL" && -d "$WIN_DESKTOP_WSL" ]]; then
      SHORTCUT_PATH="$WIN_DESKTOP_WSL/Gemini-Web-CLI-WSL.cmd"
      # NOTE: cmd.exe must NOT quote the -d value. `wsl.exe -d "Ubuntu-24.04-compact"` from a
      # .cmd file fails with WSL_E_DISTRO_NOT_FOUND even though the same quoted form works from
      # PowerShell; unquoted (or via a set variable) it resolves correctly.
      SAFE_ROOT_CMD="${ROOT//%/%%}"
      SAFE_ROOT_CMD="${SAFE_ROOT_CMD//\"/}"
      if [[ -n "$DISTRO_NAME" && "$DISTRO_NAME" =~ ^[A-Za-z0-9._-]+$ ]]; then
        printf '@echo off\r\nset "GWBDISTRO=%s"\r\nwsl.exe -d %%GWBDISTRO%% --cd "%s" -- bash ./scripts/wsl/launch-all.sh %%*\r\n' "$DISTRO_NAME" "$SAFE_ROOT_CMD" >"$SHORTCUT_PATH"
      else
        printf '@echo off\r\nwsl.exe --cd "%s" -- bash ./scripts/wsl/launch-all.sh %%*\r\n' "$SAFE_ROOT_CMD" >"$SHORTCUT_PATH"
      fi
      echo "[Install] Created Windows Desktop shortcut: $SHORTCUT_PATH"
    else
      echo "[Install] Warning: Could not locate Windows Desktop directory; skipped Desktop shortcut." >&2
    fi
  fi

  echo ""
  echo "[Install] Done! Next steps (WSL):"
  echo "  1. Start via './scripts/wsl/launch-all.sh' inside WSL (or double-click Gemini-Web-CLI-WSL.cmd on Windows Desktop if created)."
  echo "  2. On first run, type '/browser' in the CLI to bring up the dedicated Windows Edge/Chrome window,"
  echo "     sign into https://gemini.google.com/app, and load the unpacked extension at:"
  echo "     $WIN_EXT_DIR"
  echo "     (Edge: edge://extensions -> Developer Mode -> Load unpacked; Chrome 137+: chrome://extensions)"
  echo "  3. Type '/browser' again to completely hide the Windows browser from desktop & taskbar (WS_EX_TOOLWINDOW, zero throttling)."
  echo "  4. Tip: '@img:' and '@file:' natively accept both WSL Linux paths (/home/...) and Windows paths (C:\\Users\\...)."
  exit 0
fi

echo ""
echo "[Install] Done! Installed virtual environment in $VENV_DIR."

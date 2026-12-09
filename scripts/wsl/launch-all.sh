#!/usr/bin/env bash
# High-speed single-process All-in-One Launcher for WSL (WSL1 / WSL2).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
VENV_PYTHON="$ROOT/venv/bin/python"
if [[ ! -x "$VENV_PYTHON" ]]; then
  VENV_PYTHON="$(command -v python3)"
fi

export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONUTF8=1
exec "$VENV_PYTHON" -m bridge.wsl_launcher --root "$ROOT" launch-all "$@"

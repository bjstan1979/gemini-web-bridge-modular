#!/usr/bin/env bash
# High-speed zero-fork WSL bridge daemon stopper (strict /proc ownership verification).
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
VENV_PYTHON="$ROOT/venv/bin/python"
if [[ ! -x "$VENV_PYTHON" ]]; then
  VENV_PYTHON="$(command -v python3 || true)"
fi

if [[ -z "${VENV_PYTHON:-}" ]]; then
  echo "[Bridge] python3 not found; cannot verify bridge PID." >&2
  exit 1
fi

export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONUTF8=1
exec "$VENV_PYTHON" -m bridge.wsl_launcher --root "$ROOT" stop-bridge "$@"

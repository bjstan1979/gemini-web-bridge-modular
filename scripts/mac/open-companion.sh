#!/usr/bin/env bash
# Open the Companion Control Panel mini-window on macOS.

set -euo pipefail

export PATH="/opt/homebrew/bin:/usr/local/bin:${PATH:-/usr/bin:/bin:/usr/sbin:/sbin}"

BROWSER="chrome"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --browser)
      if [[ $# -lt 2 ]]; then echo "Error: --browser requires a value" >&2; exit 2; fi
      BROWSER="$2"
      shift 2
      ;;
    *)
      echo "[Companion] Unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
CONFIG_PATH="$ROOT/config.json"
EXAMPLE_CONFIG_PATH="$ROOT/config.example.json"
if [[ ! -f "$CONFIG_PATH" && -f "$EXAMPLE_CONFIG_PATH" ]]; then
  cp "$EXAMPLE_CONFIG_PATH" "$CONFIG_PATH"
fi

VENV_PYTHON="$ROOT/venv/bin/python"
if [[ ! -x "$VENV_PYTHON" ]]; then
  VENV_PYTHON="$(command -v python3)"
fi

CFG_OUTPUT="$("$VENV_PYTHON" - "$CONFIG_PATH" "$ROOT" <<'PY'
import json, pathlib, sys
p = pathlib.Path(sys.argv[1])
root = pathlib.Path(sys.argv[2])
cfg = {}
if p.exists():
    try:
        cfg = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        cfg = {}
profiles = cfg.get("profiles") or {}
print(str(cfg.get("host") or "127.0.0.1"))
print(int(cfg.get("port") or 18765))
print(str(profiles.get("root_dir") or (root / "profiles")))
PY
)"

BRIDGE_HOST="$(printf '%s\n' "$CFG_OUTPUT" | sed -n '1p')"
BRIDGE_PORT="$(printf '%s\n' "$CFG_OUTPUT" | sed -n '2p')"
PROFILES_ROOT="$(printf '%s\n' "$CFG_OUTPUT" | sed -n '3p')"
BASE_URL="http://${BRIDGE_HOST}:${BRIDGE_PORT}"

if ! curl --noproxy '*' -fsS --max-time 2 "${BASE_URL}/api/health" >/dev/null 2>&1; then
  bash "$SCRIPT_DIR/start-engine.sh" --skip-browser
fi

CHROME_PATHS=(
  "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
  "$HOME/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
)
EDGE_PATHS=(
  "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"
  "$HOME/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"
)

if [[ "$BROWSER" == "edge" ]]; then
  ORDER=("${EDGE_PATHS[@]}" "${CHROME_PATHS[@]}")
else
  ORDER=("${CHROME_PATHS[@]}" "${EDGE_PATHS[@]}")
fi

BROWSER_EXE=""
for p in "${ORDER[@]}"; do
  if [[ -x "$p" ]]; then
    BROWSER_EXE="$p"
    break
  fi
done

if [[ -z "$BROWSER_EXE" ]]; then
  open "$BASE_URL"
  echo "[Companion] Opened in default browser: $BASE_URL"
  exit 0
fi

COMPANION_PROFILE="$PROFILES_ROOT/_companion"
mkdir -p "$COMPANION_PROFILE"

nohup "$BROWSER_EXE" \
  "--user-data-dir=$COMPANION_PROFILE" \
  "--app=$BASE_URL" \
  "--window-size=460,760" \
  "--no-first-run" \
  "--no-default-browser-check" \
  >/dev/null 2>&1 </dev/null &

echo "[Companion] Opened mini-window for $BASE_URL"

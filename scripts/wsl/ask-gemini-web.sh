#!/usr/bin/env bash
# Headless ask to the local Gemini Web Bridge with health check + clean output.
# Usage:
#   ask-gemini-web.sh "your question"
#   git diff | ask-gemini-web.sh "Review this diff"
#   ask-gemini-web.sh --raw "question"        # pass /raw prefix (skip MCP connectors)
#   ask-gemini-web.sh --web "search query"    # pass /web prefix (native Google Search)
#   ask-gemini-web.sh --progress [target] [--full]  # inspect live conversation progress (active tab or target)
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PY="$ROOT/venv/bin/python"
if [[ ! -x "$PY" ]]; then
  PY="$(command -v python3 || true)"
fi
if [[ -z "$PY" ]]; then
  echo "ERROR: Python interpreter not found (checked $ROOT/venv/bin/python and python3)." >&2
  exit 1
fi

read -r HOST PORT < <("$PY" -c '
import json, pathlib, sys
p = pathlib.Path(sys.argv[1]) / "config.json"
host, port = "127.0.0.1", 18765
if p.is_file():
    try:
        cfg = json.loads(p.read_text(encoding="utf-8"))
        host = str(cfg.get("host") or host)
        port = int(cfg.get("port") or port)
    except Exception:
        pass
print(host, port)
' "$ROOT")
BASE="http://${HOST}:${PORT}"

mode="ask"
prefix=""
full_flag=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --raw)
      prefix="/raw"
      shift
      ;;
    --web)
      prefix="/web"
      shift
      ;;
    --progress|--live)
      mode="progress"
      shift
      ;;
    --full)
      full_flag="--full"
      shift
      ;;
    *)
      break
      ;;
  esac
done

# Loopback must never go through a proxy.
unset HTTP_PROXY HTTPS_PROXY ALL_PROXY http_proxy https_proxy all_proxy
export NO_PROXY="127.0.0.1,localhost,${HOST}"
export no_proxy="127.0.0.1,localhost,${HOST}"

if ! curl --noproxy '*' -fsS --max-time 3 "$BASE/api/health" >/dev/null 2>&1; then
  echo "ERROR: Gemini Web Bridge is not reachable at $BASE. Start it first (scripts/wsl/launch-all.sh)." >&2
  exit 3
fi

if [[ "$mode" == "progress" ]]; then
  target_parts=()
  for arg in "$@"; do
    if [[ "$arg" == "--full" ]]; then
      full_flag="--full"
    else
      target_parts+=("$arg")
    fi
  done
  target="${target_parts[*]:-}"
  cmd=("$PY" "$ROOT/bridge/cli.py" --progress)
  if [[ -n "$target" ]]; then
    cmd+=("$target")
  fi
  if [[ -n "$full_flag" ]]; then
    cmd+=("$full_flag")
  fi
  cmd+=(--json)
  "${cmd[@]}"
  exit $?
fi

if [[ $# -lt 1 ]]; then
  echo "Usage: $0 [--raw|--web] <question> | [--progress [target] [--full]]" >&2
  exit 2
fi

question="$*"

if [[ -n "$prefix" ]]; then
  question="${prefix} ${question}"
fi

"$PY" "$ROOT/bridge/cli.py" -p "$question" --json

#!/usr/bin/env bash
# Headless ask to the local Gemini Web Bridge with health check + clean output.
# Usage:
#   ask-gemini-web.sh "your question"
#   git diff | ask-gemini-web.sh "Review this diff"
#   ask-gemini-web.sh --raw "question"        # pass /raw prefix (skip MCP connectors)
#   ask-gemini-web.sh --web "search query"    # pass /web prefix (native Google Search)
#   ask-gemini-web.sh --session agent-a "question"  # run in an isolated concurrent Chrome window slot
#   ask-gemini-web.sh --timeout 180 "question"      # custom per-call timeout in seconds (exit 124 on timeout)
#   ask-gemini-web.sh --progress [target] [--full]  # inspect live conversation progress (active tab or target)
#   ask-gemini-web.sh --session agent-a --progress  # inspect live progress for a named concurrent session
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
session_id=""
timeout_s=""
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
    --session)
      if [[ $# -lt 2 ]]; then
        echo "ERROR: --session requires a session name." >&2
        exit 2
      fi
      session_id="$2"
      shift 2
      ;;
    --session=*)
      session_id="${1#--session=}"
      shift
      ;;
    --timeout)
      if [[ $# -lt 2 ]]; then
        echo "ERROR: --timeout requires seconds." >&2
        exit 2
      fi
      timeout_s="$2"
      shift 2
      ;;
    --timeout=*)
      timeout_s="${1#--timeout=}"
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
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --full)
        full_flag="--full"
        shift
        ;;
      --session)
        if [[ $# -lt 2 ]]; then
          echo "ERROR: --session requires a session name." >&2
          exit 2
        fi
        session_id="$2"
        shift 2
        ;;
      --session=*)
        session_id="${1#--session=}"
        shift
        ;;
      *)
        target_parts+=("$1")
        shift
        ;;
    esac
  done
  target="${target_parts[*]:-}"
  cmd=("$PY" "$ROOT/bridge/cli.py")
  if [[ -n "$session_id" ]]; then
    cmd+=(--session "$session_id")
  fi
  cmd+=(--progress)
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
  echo "Usage: $0 [--session <id>] [--timeout <sec>] [--raw|--web] <question> | [--session <id>] --progress [target] [--full]" >&2
  exit 2
fi

question="$*"

if [[ -n "$prefix" ]]; then
  question="${prefix} ${question}"
fi

cmd=("$PY" "$ROOT/bridge/cli.py")
if [[ -n "$session_id" ]]; then
  cmd+=(--session "$session_id")
fi
if [[ -n "$timeout_s" ]]; then
  cmd+=(--timeout "$timeout_s")
fi
cmd+=(-p "$question" --json)
"${cmd[@]}"

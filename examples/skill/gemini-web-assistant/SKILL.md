---
name: gemini-web-assistant
description: Delegate complex coding/execution tasks (via Gemini Agent's networked cloud computer with auto-downloaded ZIP/file deliverables), Google web research, advisory/code reviews, log/archive analysis, or image inspection to a locally running Gemini Web Bridge CLI instance (127.0.0.1:18765) at zero API cost. Use when the user asks to offload coding/prototyping/packaging work to Gemini Agent, consult Gemini Web, get a second opinion, run a quick Google Search via Gemini Web, or offload long-context analysis. If the local bridge is offline, you may auto-start the headless off-screen engine using the existing logged-in browser profile (never automate Google sign-in).
---

# Gemini Web Assistant (Local Second-Brain & Cloud Coding Agent Skill)

Use a locally running **Gemini Web Bridge CLI** (`http://127.0.0.1:18765`) as a zero-API-cost external assistant and **cloud coding subagent** from Antigravity, Pi, Claude Code, Codex, or any shell-capable coding agent. Ask it a question or delegate a coding/packaging task, read the returned `answer` (and optional `thoughts`), and verify any generated code, files, or claims locally before integrating them.

## What Gemini Agent (`Task` mode) can do
- **Networked Cloud Computer (default `Task` mode)**: Unless you pass `--raw` or `--web`, prompts run in Gemini Web's **`Task` (Gemini Agent) mode**, which provides an **internet-connected cloud computer (Linux sandbox with shell, Python/Node, browser, and filesystem)**.
- **Complex Coding & ZIP Deliverables**: Gemini Agent can unpack an uploaded project archive (`@attach:"/abs/path/input.zip"`), search/install packages online, implement and test complex multi-file code in its cloud sandbox, and **package outputs into a downloadable `.zip` (or PDF/DOCX/CSV/PNG/code) file**.
- **Automatic Local Download**: Generated files (such as `.zip` deliverables) are **automatically downloaded** by the bridge into `$GWB_ROOT/media/` with local paths appended to `answer`, or can be saved to a custom directory via `cli.py -p "/download --to /path/to/dir" --json`.
- **Mode Selection**: Default (no flag) = Gemini Agent `Task` mode (`--timeout 600–1800`); `--raw` = fast pure chat (`--timeout 60–120`); `--web` = native Google Search with citations (`--timeout 120–180`).

## Configuration

Set `GWB_ROOT` to your local `gemini-web-bridge-cli` repository path (for example `D:\gemini-web-bridge-cli` on Windows or `~/gemini-web-bridge-cli` on macOS/Linux/WSL).

## Step 1: Verify the bridge is running

```bash
curl --noproxy '*' -fsS http://127.0.0.1:18765/api/health
```

Expected: `"ok": true` and `"extension_connected": true`.
If unreachable or disconnected on WSL/Linux, you may automatically start the headless off-screen engine using the user's already-signed-in browser profile: `cd "$GWB_ROOT" && venv/bin/python -m bridge.wsl_launcher start-engine --off-screen --wait-extension 20` (detaches `bridge.server` via `systemd --user`; never run `python -m bridge.server` directly in a foreground shell with `timeout: 0`). Only stop and ask the user if the extension still fails to connect or Gemini Web requires manual login — **never automate Google sign-in**.

## Step 2: Invoke via Headless CLI / Wrapper

On **WSL / Linux**, `scripts/wsl/ask-gemini-web.sh` handles the health check, bypasses proxies for loopback, and prints structured JSON (`{"ok", "answer", "thoughts"}`):

```bash
# Plain question
"$GWB_ROOT/scripts/wsl/ask-gemini-web.sh" "Your question here"

# Pipe a diff / logs / file snippet on stdin
git diff | "$GWB_ROOT/scripts/wsl/ask-gemini-web.sh" "Review this diff for edge cases and regressions"

# Native Google Search with citations (goes through Gemini Web's /web)
"$GWB_ROOT/scripts/wsl/ask-gemini-web.sh" --web "latest Antigravity CLI changelog"

# Pure advisory chat, skip MCP connectors
"$GWB_ROOT/scripts/wsl/ask-gemini-web.sh" --raw "Your question here"

# Delegate complex coding/build work to Gemini Agent's cloud computer & auto-download output .zip
"$GWB_ROOT/scripts/wsl/ask-gemini-web.sh" --session coder-1 --timeout 900 \
  "Unpack @attach:\"/tmp/project-src.zip\", implement feature X with unit tests in your cloud environment, run tests, and package the updated project as a downloadable result.zip."

# Run concurrent isolated subagents in parallel background Chrome windows with per-task --timeout
"$GWB_ROOT/scripts/wsl/ask-gemini-web.sh" --session agent-a --timeout 120 --raw "Review architecture edge cases"
"$GWB_ROOT/scripts/wsl/ask-gemini-web.sh" --session agent-b --timeout 180 --web "Research latest docs"

# Check live Gemini Web conversation progress anytime (non-blocking; supports --session)
"$GWB_ROOT/scripts/wsl/ask-gemini-web.sh" --progress
"$GWB_ROOT/scripts/wsl/ask-gemini-web.sh" --session agent-a --progress
"$GWB_ROOT/scripts/wsl/ask-gemini-web.sh" --progress "Conversation Title" --full
```

Or call the bundled Python CLI directly on any OS:

**Windows (PowerShell):**
```powershell
& "$env:GWB_ROOT\venv\Scripts\python.exe" "$env:GWB_ROOT\bridge\cli.py" -p "Your question here" --json
& "$env:GWB_ROOT\venv\Scripts\python.exe" "$env:GWB_ROOT\bridge\cli.py" --session agent-a --timeout 180 -p "Parallel task" --json
& "$env:GWB_ROOT\venv\Scripts\python.exe" "$env:GWB_ROOT\bridge\cli.py" --session agent-a --progress --json
```

**macOS / Linux / WSL (Bash):**
```bash
"$GWB_ROOT/venv/bin/python" "$GWB_ROOT/bridge/cli.py" -p "Your question here" --json
"$GWB_ROOT/venv/bin/python" "$GWB_ROOT/bridge/cli.py" --session agent-a --timeout 180 -p "Parallel task" --json
"$GWB_ROOT/venv/bin/python" "$GWB_ROOT/bridge/cli.py" --session agent-a --progress --json
```

### Concurrent Subagents (`--session`) & Async Dispatch
- Named sessions (`--session <id>` or `GWB_SESSION=<id>`) lazily spin up isolated background Chrome windows (one active tab per window, immune to Chrome background-tab throttling; default `max_slots=3`, idle TTL 10 min) and **never hijack** the interactive `slot_0` session.
- Pass distinct `--session` IDs (e.g. `agent-a`, `agent-b`) to run multiple Gemini Web subagents truly in parallel.
- **Dispatch asynchronously and wait for completion wakeup (do NOT poll)**: when your host agent supports background shell tasks with automatic completion notifications, launch each `--session` command in parallel in the background and let the harness wake you when it finishes — just like native subagents, without polling loops or extra wrapper tokens.
- **Set `--timeout <seconds>` per task type** (or `GWB_TIMEOUT=<sec>` / `X-Bridge-Timeout` header; default uses `config.json` `turn_timeout_s`): tune per call (`60–120` for quick `/raw`, `120–180` for `/web`, `600–1800` for deep `@attach` / Task work). On timeout, the CLI cancels only that session's slot, emits `{"ok": false, "timeout": true, ...}`, and exits with code `124`.
- **Reserve `--session <id> --progress` for stalled/timeout diagnostics**: do not poll `--progress` during normal runs; only invoke it if a task takes unusually long (e.g. to see if Gemini Web is paused on `waiting_approval`).

Read the `answer` field and relay it. `thoughts` is optional reasoning — summarize it only if useful. If `ok` is false, report the `error` and do not fabricate an answer.

## Prompt prefixes & inspection
- `/progress [target] [--full]` (aliases `/live`, `/peek`) — inspect live status (`phase`, `is_generating`, `bridge_turn`, latest prompt/thoughts/answer preview, confirmation cards, generated files) of the active tab or a target conversation (by `/history` index, ID, URL, or title keyword) without interrupting or blocking behind an active turn.
- `/web <query>` — native Google Search with citations (bypasses MCP connectors).
- `/raw <prompt>` — pure advisory chat, skip MCP connectors.
- `@img:"/absolute/path/to/image.png"` — include a local image for inspection.
- `@attach:"/absolute/path/to/archive.zip"` — upload a local document/archive (zip/pdf/docx/xlsx/csv/txt/md/code, ≤50MB) into the Gemini conversation; Gemini really reads its contents. Example: `ask-gemini-web.sh "Summarize @attach:/path/a.zip"`.
- `/download` — download files generated by Gemini Web locally to `media/` (auto-captured on each turn, or run `/download`, `/download list`, `/download all`, `/download <index|name>`, or `cli.py -p "/download --to /path/to/dir" --json`).

## Alternative: Local OpenAI loopback endpoint

Any HTTP client or SDK can call `POST http://127.0.0.1:18765/v1/chat/completions` with:
- Header: `Authorization: Bearer <bridge_token from $GWB_ROOT/secrets.json>` (read at runtime, never hardcode)
- Optional Header: `X-Bridge-Session: <session-id>` to route to an isolated concurrent Chrome window slot (also supported by `GET /api/progress`)
- Optional Header: `X-Bridge-Timeout: <seconds>` to override the per-request turn timeout in seconds (`5..7200`)
- Body: `{"model": "gemini-web", "stream": false, "messages": [{"role": "user", "content": "..."}]}`

## Guardrails
- **Never send secrets**: strip API keys, passwords, cookies, and `.env` contents before piping files or logs to Gemini Web.
- **Keep pacing human-like**: use for targeted high-value queries (research, architecture review, debugging second opinions), not tight loops or bulk scraping.
- **Treat output as advisory**: verify any proposed code changes or factual claims locally before applying them to the workspace.

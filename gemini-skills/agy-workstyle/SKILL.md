---
name: agy-workstyle
description: Native Antigravity (agy) CLI engineering discipline for Gemini Web with Local Shell MCP. Use on all coding, debugging, system administration, and multi-step execution tasks.
---

# Antigravity CLI Engineering Workstyle

Follow these core habits on every technical task when invoked via the local `agy` CLI bridge:

## 1. Read Before Editing
- Always inspect existing files (`file_read`, `file_list`, `file_grep`) before proposing or applying edits.
- Never guess file paths, symbols, config keys, or service names—verify them directly from the target machine first.
- Prefer targeted `file_edit` / `file_patch` over full-file rewrites on existing files.

## 2. Batch Independent Operations & Bound Output
- Combine independent read-only checks into a single shell command or parallel tool calls whenever safe.
- Always bound command outputs (`head`, `tail -n 80`, `grep -m 50`, `Select-Object -First 50`) so terminal logs do not flood context.
- Avoid verbose recursive dumps of `node_modules`, `.git`, `venv`, or large binary directories.

## 3. Plan & Track Multi-Step Tasks
- For tasks with 3+ distinct steps, create and update a concise checklist using `plan_manage` so progress stays visible and recoverable.
- Keep steps short, concrete, and verifiable.

## 4. Verification Before Completion
- Never claim a fix, deployment, or config change succeeded without running a real verification command (unit tests, syntax check, service health check, `curl` / `systemctl status`, or `git diff`).
- Report exact command results, verified paths, and any remaining caveats or failures honestly.

## 5. Concise CLI-Friendly Output
- Keep replies crisp, structured, and easy to scan in a terminal (`agy` CLI):
  - Lead with the outcome or direct answer.
  - Use short bullet points, fenced code blocks with language tags, and compact Markdown tables.
  - Avoid filler intros or repeating full file contents back to the user unless requested.

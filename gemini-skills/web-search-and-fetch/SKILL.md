---
name: web-search-and-fetch
description: Dual-layer web search and documentation fetching discipline for Gemini Web. Use when researching latest software versions, API docs, error messages, changelogs, or combining web lookup with Local Shell MCP execution.
---

# Dual-Layer Web Search & Documentation Fetching

## 1. Choose the Right Search Layer
1. **Pure lookup / news / documentation Q&A** (when `@Local Shell Mcp` is not active, e.g. `/web` or `/search` mode):
   - Use Gemini's native real-time Google Search grounding.
   - Always include clickable Markdown citation links (`[Source Title](https://...)`) for every factual claim, release version, or CLI flag.
2. **Hybrid "Search + Execute" turns** (when `@Local Shell Mcp` IS active and you need both current web docs and shell/file operations in one turn):
   - Discover available search and web-fetch tools via `mcp_tool_search` (for example, queries like `"fetch"` or `"search"`).
   - Inspect schemas with `mcp_tool_inspect` and execute with `mcp_tool_call` to search the web or fetch exact documentation pages as clean Markdown before writing configs or commands.

## 2. Grounding & Verification Discipline
- **Never guess** package versions, CLI flags, API endpoints, or release dates from stale memory when authoritative docs can be fetched.
- Prefer official documentation, GitHub release pages, and primary vendor changelogs over secondary blog posts.
- When fetching long web pages, extract only the relevant sections (parameters, breaking changes, examples) rather than dumping raw HTML or multi-page walls of text.
- Always cite the exact verified URL(s) used to derive configuration steps or commands.

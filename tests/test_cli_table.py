"""Tests for Markdown table rendering and alignment in bridge.cli."""
import io
import sys
from rich.cells import cell_len

from bridge import cli


SAMPLE_TABLE_MD = """\
以下是整理结果：

| 项目与链接 | 预算 / 报酬 | 截止 / 状态 | 核心需求 |
| --- | --- | --- | --- |
| [Vibe Coder 远程合同 (Agentplace)](https://example.com/agentplace/vibe-coder) | **$2,500+/月**（可同时接私单） | **12月3日 23:59 PT 截止报名**（东京时间 12月4日 16:59） | 用 Cursor / Lovable / Bolt / Replit / Claude Code 为中小企业搭建并集成 AI Agent；通过 12月4–7日 免费 72 小时线上黑客松直接考核 |
| [Finish Part-Built E-Commerce Webapp (Freelancer)](https://example.com/freelancer/ecom) | **₹75,000–150,000 INR**（约 $900–$1,800 USD） | Open（剩约 5 天，184 人竞标） | 接手客户已 vibe coding 做到 60–70% 的电商 Web 应用，做代码审计并补完结账、支付、商品管理与账号体验至可上线收款 |

注：管道符 `a | b` 在普通正文里不应误触发表格。
"""


def test_cjk_markdown_table_renders_aligned_within_terminal_width():
    lines = cli._render_markdown_table_ansi(
        [ln for ln in SAMPLE_TABLE_MD.splitlines() if ln.strip().startswith("|")],
        width=100,
    )
    assert len(lines) >= 8
    plain_lines = [cli._ANSI_STRIP_RE.sub("", ln) for ln in lines]
    # Every line of the rendered Rich rounded box must have identical display width <= 100
    widths = {cell_len(ln) for ln in plain_lines}
    assert len(widths) == 1, f"Table rows are misaligned! Observed widths: {widths}"
    table_width = widths.pop()
    assert 40 <= table_width <= 100
    # Horizontal divider borders present (no vertical │ bars) and raw Markdown pipes are gone
    assert plain_lines[0].strip().startswith("─") and plain_lines[0].strip().endswith("─")
    assert plain_lines[-1].strip().startswith("─") and plain_lines[-1].strip().endswith("─")
    assert "│" not in "\n".join(plain_lines)
    joined = "\n".join(plain_lines)
    assert "项目与链接" in joined
    assert "Vibe Coder" in joined
    assert "Freelancer" in joined and "INR" in joined
    assert "https://example.com/agentplace/vibe-coder" not in joined  # hidden inside OSC 8 link
    assert "https://example.com/agentplace/vibe-coder" in "\n".join(lines)  # preserved in OSC 8 escape


def test_escaped_pipe_inside_cell_does_not_shift_columns():
    md_lines = [
        "| 命令 | 说明 |",
        "| --- | --- |",
        r"| `a \| b` | 管道符测试 |",
    ]
    rows = [cli._split_table_row(ln) for ln in md_lines]
    assert rows[0] == ["命令", "说明"]
    assert rows[2] == ["`a | b`", "管道符测试"]
    rendered = cli._render_markdown_table_ansi(md_lines, width=80)
    plain = [cli._ANSI_STRIP_RE.sub("", ln) for ln in rendered]
    assert len({cell_len(ln) for ln in plain}) == 1
    assert "a | b" in "\n".join(plain)


def test_stream_renderer_and_replay_renderer_both_format_tables(monkeypatch):
    buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buf)
    monkeypatch.setattr(cli, "_typewriter_ansi", lambda text: buf.write(text))
    renderer = cli._StreamRenderer()
    # Feed chunk-by-chunk across line boundaries to simulate real SSE streaming
    for i in range(0, len(SAMPLE_TABLE_MD), 17):
        renderer.emit_answer(SAMPLE_TABLE_MD[i : i + 17])
    renderer.flush()
    streamed = buf.getvalue()
    assert "────────" in streamed and "│" not in streamed
    assert "管道符" in streamed and "不应误触发表格" in streamed

    # Replay renderer (used by Ctrl+T / history) must also render aligned horizontal-divider table
    replay_lines = cli._render_answer_lines_ansi(SAMPLE_TABLE_MD)
    replay_joined = "\n".join(cli._ANSI_STRIP_RE.sub("", ln) for ln in replay_lines)
    assert "────────" in replay_joined and "│" not in replay_joined
    assert "以下是整理结果：" in replay_joined
    assert "不应误触发表格" in replay_joined

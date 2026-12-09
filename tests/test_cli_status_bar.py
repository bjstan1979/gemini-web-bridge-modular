"""Regression tests for the CLI's pinned status bar (the bottom HUD).

Two real rendering bugs are pinned here, both observed in Windows Terminal on WSL:

1. The bar was painted into the middle of the transcript instead of on the last
   row. Cause: the code set a scroll region with `CSI 1;{rows-1} r`, which
   Windows Terminal does not honour the way xterm does.

2. Text was garbled -- `Neon - Task` rendered as `N on - T sk`. Cause: the bar
   was drawn with DECSC/DECRC (`CSI 7` / `CSI 8`). The spinner thread writes
   between the save and the restore, so the restore landed on the wrong row and
   a shorter line left fragments of the previous longer one.

The drawing logic is a pure function so it can be asserted without a tty.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from bridge.cli import (
    _render_ansi_status_bar,
    find_stale_tty_cli_pids,
    is_orphaned_background_cli,
    status_bar_draw_sequence,
)

ESC = "\033"


def _seq(bar: str = "BAR", cols: int = 120, rows: int = 40) -> str:
    return status_bar_draw_sequence(bar, os.terminal_size((cols, rows)))


def test_draws_on_the_last_row() -> None:
    seq = _seq(rows=40)
    assert f"{ESC}[40;1H" in seq, "the bar must be positioned on the last terminal row"


def test_never_sets_a_scroll_region() -> None:
    """`CSI r` is what pushed the bar into the transcript on Windows Terminal."""
    seq = _seq()
    assert f"{ESC}[r" not in seq
    # A scroll region looks like CSI 1;{n}r
    assert not any(part.endswith("r") and ";" in part for part in seq.split(ESC))


def test_never_relies_on_save_restore_cursor() -> None:
    """CSI 7 / CSI 8 race with the spinner thread and scramble the line."""
    seq = _seq()
    assert f"{ESC}7" not in seq, "DECSC must not be used while streaming"
    assert f"{ESC}8" not in seq, "DECRC must not be used while streaming"


def test_erases_the_row_before_drawing() -> None:
    """Without an erase, a shorter line leaves fragments of the longer one."""
    seq = _seq(bar="Neon - Task")
    erase_idx = seq.find(f"{ESC}[2K")
    bar_idx = seq.find("Neon")
    assert erase_idx != -1, "the row must be cleared before drawing"
    assert -1 < erase_idx < bar_idx, "erase must precede the new text"


def test_parks_cursor_above_the_bar() -> None:
    """Body output must not overwrite the bar."""
    seq = _seq(rows=40)
    assert seq.endswith(f"{ESC}[39;1H"), "cursor must return to the last content row"


def test_skips_tiny_terminals() -> None:
    assert _seq(rows=5) == ""
    assert _seq(rows=6) != ""


def test_bar_content_has_no_control_sequences_of_its_own() -> None:
    """The renderer must not sneak in positioning codes of its own."""
    bar = _render_ansi_status_bar(
        {
            "ok": True,
            "extension_connected": True,
            "extension": {"active_model": "Neon", "chat_mode": "Task"},
            "session": {"turn_count": 0},
            "usage": {},
        },
        busy=False,
    )
    assert "Neon" in bar and "Task" in bar
    assert f"{ESC}[r" not in bar
    assert f"{ESC}7" not in bar and f"{ESC}8" not in bar
    # Ends by clearing to end of line so trailing text cannot leak.
    assert f"{ESC}[K" in bar


def test_find_stale_tty_cli_pids_matches_only_background_cli_on_same_tty(tmp_path: Path) -> None:
    """Only orphaned/background `bridge.cli` processes on the exact same TTY are reaped."""

    def _make_proc(pid: int, cmdline: list[str], pgrp: int, fd1_target: str) -> None:
        pdir = tmp_path / str(pid)
        (pdir / "fd").mkdir(parents=True)
        (pdir / "cmdline").write_bytes(b"\x00".join(s.encode() for s in cmdline) + b"\x00")
        # /proc/<pid>/stat format: pid (comm) state ppid pgrp session ...
        (pdir / "stat").write_text(f"{pid} (python) S 441 {pgrp} 100 0 200 0\n", encoding="utf-8")
        os.symlink(fd1_target, pdir / "fd" / "1")

    # Stale orphaned bridge.cli on same TTY (different pgrp -> SHOULD be reaped)
    _make_proc(1001, ["/venv/bin/python", "-m", "bridge.cli"], pgrp=900, fd1_target="/dev/pts/9")
    # Current foreground bridge.cli (self -> MUST NOT be reaped)
    _make_proc(1002, ["/venv/bin/python", "-m", "bridge.cli"], pgrp=200, fd1_target="/dev/pts/9")
    # Another bridge.cli in the same foreground pgrp -> MUST NOT be reaped
    _make_proc(1003, ["/venv/bin/python", "-m", "bridge.cli"], pgrp=200, fd1_target="/dev/pts/9")
    # Another bridge.cli on a DIFFERENT TTY -> MUST NOT be reaped
    _make_proc(1004, ["/venv/bin/python", "-m", "bridge.cli"], pgrp=901, fd1_target="/dev/pts/10")
    # Unrelated background process on the same TTY -> MUST NOT be reaped
    _make_proc(1005, ["/bin/bash"], pgrp=902, fd1_target="/dev/pts/9")
    # Direct script invocation on same TTY in background pgrp -> SHOULD be reaped
    _make_proc(1006, ["python3", "/home/stan/repo/bridge/cli.py"], pgrp=903, fd1_target="/dev/pts/9")

    stale = find_stale_tty_cli_pids(
        "/dev/pts/9",
        self_pid=1002,
        fg_pgid=200,
        uid=None,
        proc_root=tmp_path,
    )
    assert sorted(stale) == [1001, 1006]


def test_is_orphaned_background_cli_logic() -> None:
    assert is_orphaned_background_cli(initial_ppid=500, current_ppid=441, is_foreground=False) is True
    assert is_orphaned_background_cli(initial_ppid=500, current_ppid=500, is_foreground=False) is False
    assert is_orphaned_background_cli(initial_ppid=500, current_ppid=441, is_foreground=True) is False
    assert is_orphaned_background_cli(initial_ppid=500, current_ppid=500, is_foreground=True) is False

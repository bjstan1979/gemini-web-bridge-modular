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
from typing import Any

import pytest

from bridge.cli import _render_ansi_status_bar, status_bar_draw_sequence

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

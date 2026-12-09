"""Guard the turn timeout configuration.

Long review-style turns (whole-repo audit, patch generation, repackaging) run
well past ten minutes. When the timeout was 600s the CLI aborted its wait while
Gemini was still working, the turn was recorded as `status=error (0 chars)`, and
the finished answer plus its downloadable artifact were stranded in the page.

The value therefore has to stay generous in all three places that can supply it,
and the code-level fallback must agree with them, otherwise a config without an
explicit `stream.turn_timeout_s` silently reintroduces the 10-minute cap.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SERVER_PY = REPO_ROOT / "bridge" / "server.py"
CONFIG_JSON = REPO_ROOT / "config.json"
CONFIG_EXAMPLE = REPO_ROOT / "config.example.json"

MIN_ACCEPTABLE = 3600


def _default_stream_timeout() -> int:
    """The hard-coded default inside `load_config()`."""
    src = SERVER_PY.read_text(encoding="utf-8")
    match = re.search(r'"stream":\s*\{"settle_ms":\s*\d+,\s*"turn_timeout_s":\s*(\d+)\}', src)
    assert match, "could not locate the stream defaults in load_config()"
    return int(match.group(1))


def _runtime_fallback_timeout() -> int:
    """The `or N` fallback used when building the turn payload."""
    src = SERVER_PY.read_text(encoding="utf-8")
    match = re.search(r'timeout_s = float\(stream_cfg\.get\("turn_timeout_s"\) or (\d+)\)', src)
    assert match, "could not locate the turn_timeout_s fallback"
    return int(match.group(1))


def test_code_defaults_are_generous() -> None:
    assert _default_stream_timeout() >= MIN_ACCEPTABLE, (
        "load_config()'s default turn timeout is too small for long turns"
    )
    assert _runtime_fallback_timeout() >= MIN_ACCEPTABLE, (
        "the payload fallback must not silently clamp long turns to a short timeout"
    )


def test_code_defaults_agree() -> None:
    assert _default_stream_timeout() == _runtime_fallback_timeout(), (
        "the two code-level defaults disagree, so behavior depends on which path runs"
    )


@pytest.mark.parametrize("path", [CONFIG_JSON, CONFIG_EXAMPLE], ids=["config", "config.example"])
def test_shipped_configs_are_generous(path: Path) -> None:
    if not path.exists():
        pytest.skip(f"{path.name} not present")
    cfg = json.loads(path.read_text(encoding="utf-8"))
    value = (cfg.get("stream") or {}).get("turn_timeout_s")
    assert isinstance(value, int), f"{path.name} has no integer stream.turn_timeout_s"
    assert value >= MIN_ACCEPTABLE, f"{path.name} caps turns below {MIN_ACCEPTABLE}s"

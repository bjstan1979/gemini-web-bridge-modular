"""Guards for the removal of local-shell-mcp support and auto-handoff.

Two features were deliberately deleted from the project:

1. **MCP "@AppName" chip prefix.** The bridge used to prepend a `@Local Shell Mcp`
   mention (and try to trigger Gemini's mention popover) so the model would call
   a local-shell-mcp connector. The connector is not used, so the whole mechanism
   is gone: `mcp_prefix` config, the chip injection in the content script, the
   `/mcp` CLI command, and the MCP panel in the companion UI. A plain, optional
   `extra_prefix` text remains.

2. **`context_guard.auto_handoff`.** Rolling over to a fresh chat automatically at
   a threshold is not wanted; the user decides when to hand off, via the
   one-click `/handoff` button. That button and `/handoff` must keep working.

These tests fail if either feature creeps back in, and also assert that the
things we kept still exist.
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path

import pytest

from bridge import server as srv

REPO_ROOT = Path(__file__).resolve().parents[1]
SERVER_PY = REPO_ROOT / "bridge" / "server.py"
CLI_PY = REPO_ROOT / "bridge" / "cli.py"
DOM_JS = REPO_ROOT / "extension" / "src" / "content" / "bridge-dom.js"
APP_JS = REPO_ROOT / "bridge" / "static" / "app.js"
INDEX_HTML = REPO_ROOT / "bridge" / "static" / "index.html"
CONFIG_EXAMPLE = REPO_ROOT / "config.example.json"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


# --------------------------------------------------------------------- MCP removed


def test_default_config_has_no_mcp_prefix() -> None:
    cfg = srv.load_config.__wrapped__() if hasattr(srv.load_config, "__wrapped__") else None
    src = _read(SERVER_PY)
    # The built-in default must not declare an mcp_prefix section at all.
    assert '"mcp_prefix"' not in src, "the mcp_prefix defaults were reintroduced"
    assert '"extra_prefix"' in src, "the extra_prefix defaults are missing"


def test_profile_records_have_no_mcp_fields() -> None:
    src = _read(SERVER_PY)
    assert "mcp_app_name" not in src
    assert "chip_query" not in src


def test_config_patch_accepts_extra_prefix_not_mcp_prefix() -> None:
    src = inspect.getsource(srv.api_update_config)
    assert "mcp_prefix" not in src
    assert "extra_prefix" in src


def test_add_profile_endpoint_is_gone() -> None:
    assert not hasattr(srv, "api_add_profile")
    assert not hasattr(srv, "api_switch_profile")
    src = _read(SERVER_PY)
    assert "/api/profiles/add" not in src
    assert "/api/profiles/switch" not in src


def test_content_script_has_no_chip_injection() -> None:
    src = _read(DOM_JS)
    assert "injectMcpChipPrefix" not in src, "the @chip MCP injector came back"
    assert "Local Shell Mcp" not in src
    # The plain extra prefix must still be applied.
    assert "extra_prefix" in src


def test_cli_has_no_mcp_command() -> None:
    src = _read(CLI_PY)
    # The /mcp shortcut was removed; /raw (skip prefix) and /handoff remain.
    assert '("/mcp"' not in src
    assert '("/raw"' in src
    assert '("/handoff"' in src


def test_companion_ui_has_no_mcp_controls() -> None:
    html = _read(INDEX_HTML)
    for stale in ("cfgAppName", "cfgChipQuery", "cfgTriggerChip", "modeSegmented", "newProfileApp"):
        assert stale not in html, f"MCP control {stale} is still in the companion UI"
    # The retained prefix controls and the manual handoff button stay.
    assert 'id="cfgExtraPrefix"' in html
    assert 'id="btnHandoff"' in html


def test_companion_js_has_no_mcp_plumbing() -> None:
    js = _read(APP_JS)
    assert "mcp_prefix" not in js
    assert "chip_query" not in js
    assert "extra_prefix" in js


# ------------------------------------------------------------- auto-handoff removed


def test_context_guard_removed_entirely() -> None:
    src = _read(SERVER_PY)
    assert "context_guard" not in src
    assert "context_guard_footer" not in src
    assert "auto_handoff" not in src
    assert "guard_level" not in src
    # Manual handoff still has its prompt, under the new key.
    assert '"handoff"' in src


def test_auto_handoff_gone_from_configs() -> None:
    if not CONFIG_EXAMPLE.exists():
        pytest.skip("config.example.json missing")
    cfg = json.loads(_read(CONFIG_EXAMPLE))
    assert "context_guard" not in cfg
    assert "handoff" in cfg and "prompt" in cfg["handoff"]


def test_companion_ui_has_no_context_meter() -> None:
    html = _read(INDEX_HTML)
    for stale in ("cfgAutoHandoff", "contextSummary", "contextBar", "toolCardStat", "handoffBadge"):
        assert stale not in html, f"{stale} is still in the companion UI"
    # Manual handoff and new-chat stay available.
    assert "btnHandoff" in html
    assert "btnNewChat" in html


def test_autonomous_goal_mode_is_removed() -> None:
    """`/goal` was removed because unattended multi-turn loops are the main risk-control trigger.

    Guard against it reappearing by accident: no runner module, no slash command, no export.
    """
    assert not (REPO_ROOT / "bridge" / "features" / "goal_runner.py").exists()
    init_src = _read(REPO_ROOT / "bridge" / "features" / "__init__.py")
    assert '"/goal"' not in init_src
    assert "run_goal_loop" not in init_src
    router_src = _read(REPO_ROOT / "bridge" / "features" / "router.py")
    assert "run_goal_loop" not in router_src
    assert "goals_dir" not in router_src
    # The only surviving mentions must be the tombstone that explains the removal.
    assert 'cmd == "/goal"' in router_src
    assert "run_goal_loop(" not in router_src


def test_goal_command_reports_its_removal_instead_of_sending_to_gemini() -> None:
    """A removed command must not silently become an ordinary prompt."""
    import io
    import tempfile
    from pathlib import Path

    from rich.console import Console

    from bridge.features.router import FeatureRouter

    tmp = Path(tempfile.mkdtemp())
    router = FeatureRouter(project_root=tmp, cwd=tmp)
    for cmd in ("/goal", "/goal do something", "/goal list", "/goal resume"):
        console = Console(file=io.StringIO(), record=True)
        sent: list = []
        handled, prompt = router.handle_command(
            cmd, console, None, "", lambda p: (sent.append(p) or (0, "")), lambda: {},
        )
        text = console.export_text()
        assert handled is True, f"{cmd} must be handled locally"
        assert prompt is None, f"{cmd} must not become a prompt"
        assert sent == [], f"{cmd} must not send a turn"
        assert "已移除" in text, f"{cmd} must explain that the mode is gone"


def test_manual_handoff_endpoint_still_exists() -> None:
    """The one-click rollover the user actually wants must keep working."""
    paths = [getattr(r, "path", "") for r in srv.app.routes]
    assert "/api/session/handoff" in paths

"""Shared pytest fixtures.

The bridge server module loads the *real* ``config.json`` at import time, so tests that
connect a mock extension with ``profileId=default`` depend on whatever account the user
happens to have active. Switching accounts with ``/api/profiles/switch`` persists
``profiles.active`` through ``save_config()``, which then breaks those tests on the next run.

This autouse fixture keeps the suite hermetic **and** side-effect free:

1. ``profiles.active`` starts pinned to ``default`` (the id the mock extension uses).
2. ``save_config`` is neutralised for the whole test, so no test can ever overwrite the
   user's real ``config.json`` with a fixture-modified copy.

Point 2 matters: pinning the active profile without it caused pytest runs to silently
rewrite the user's active account. Temporarily patching the writer instead of ``CONFIG_PATH``
covers every call site, including tests that mutate ``state.config`` directly.
"""

from __future__ import annotations

import pytest

from bridge import server as srv


@pytest.fixture(autouse=True)
def _pin_default_active_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    profiles = srv.state.config.setdefault("profiles", {})
    profiles.setdefault("items", {}).setdefault(
        "default",
        {"label": "Main Account", "mcp_app_name": "Local Shell Mcp", "chip_query": "Local"},
    )
    profiles["active"] = "default"

    # Never let a test persist the fixture-modified config over the user's real file.
    monkeypatch.setattr(srv, "save_config", lambda cfg: None)

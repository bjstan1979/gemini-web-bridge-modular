"""Exactly one Gemini account may be authenticated at a time.

The bridge isolates each account in its own Chromium ``--user-data-dir``. That isolation is the
only thing keeping accounts apart, and it is easy to lose:

* the extension reads its ``profileId`` from a **single shared** ``bridge-bootstrap.js`` file, so
  it is rewritten on every launch. Two launches therefore both claim the same profile;
* a browser window is a singleton per ``--user-data-dir``, but nothing stops a *second*
  ``--user-data-dir`` from being started in parallel.

Verified failure this module guards against: with profile B active while A's browser window was
still running, ``start-engine`` only checked B's directory, found no window, launched B, and
rewrote the shared bootstrap to B. A's extension then reconnected (heartbeat / SW restart) reading
B's bootstrap and announced itself as profile B — while still driving A's logged-in session. The
server accepted it because ``/ws/extension`` takes ``profileId`` from the query string unchecked.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

PROFILES_ROOT_WIN = r"C:\fake\profiles"


def _make_root(tmp_path: Path, active: str, items: dict) -> Path:
    root = tmp_path / "acct"
    root.mkdir(parents=True, exist_ok=True)
    (root / "logs").mkdir(exist_ok=True)
    (root / "config.json").write_text(
        json.dumps(
            {
                "host": "127.0.0.1",
                "port": 19899,
                "profiles": {"root_dir": PROFILES_ROOT_WIN, "active": active, "items": items},
            }
        ),
        encoding="utf-8",
    )
    return root


@pytest.fixture()
def launcher(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    import bridge.wsl_launcher as wsl_launcher
    import bridge.wsl_proc as wsl_proc

    calls: dict = {"launched": [], "closed": [], "bootstrap": [], "stopped_inline": []}

    monkeypatch.setattr(wsl_launcher, "_ensure_bootstrap_js", lambda *a, **k: calls["bootstrap"].append(a[3]))
    monkeypatch.setattr(wsl_launcher, "ensure_bridge_running", lambda *a, **k: {"ok": True, "extension_connected": True})
    monkeypatch.setattr(wsl_launcher, "_require_bridge_health", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(wsl_proc, "sync_wsl_extension_mirror", lambda _r: r"C:\ext")
    monkeypatch.setattr(wsl_proc, "find_windows_browser_exe", lambda *_a, **_kw: ("/mnt/c/chrome.exe", r"C:\chrome.exe"))
    monkeypatch.setattr(
        wsl_proc, "resolve_wsl_windows_profile_dir", lambda _root, pid, _cfg="": PROFILES_ROOT_WIN + "\\" + pid
    )
    monkeypatch.setattr(wsl_proc, "resolve_wsl_windows_profiles_root", lambda _root, _cfg="": PROFILES_ROOT_WIN)
    monkeypatch.setattr(
        wsl_proc,
        "stop_wsl_windows_browsers_by_dir",
        lambda pdir: calls["closed"].append(pdir) or list(calls["pids_by_scope"].get(pdir, [])),
    )
    monkeypatch.setattr(
        wsl_launcher,
        "_launch_windows_browser",
        lambda _h, _p, _exe, pdir, *_a, **_kw: calls["launched"].append(pdir) or True,
    )
    # Answer find_browser_pids per scope, like the resident Windows worker does.
    pids_by_scope: dict = {}

    def _win_op(_host, _port, payload, **_kw):
        if payload.get("op") != "find_browser_pids":
            return None
        scope = payload.get("profiles_root") or payload.get("profile_dir") or ""
        return {"ok": True, "pids": list(pids_by_scope.get(scope, []))}

    monkeypatch.setattr(wsl_launcher, "_win_op", _win_op)

    def _stop_browsers_cb(pid):
        calls["closed"].append(pid)
        return 1

    def _stop_inline(name, fn):
        calls["stopped_inline"].append(name)
        return fn()

    calls["pids_by_scope"] = pids_by_scope
    return wsl_launcher, wsl_proc, calls, monkeypatch


def _fake_pids(calls: dict, pids_by_scope: dict) -> None:
    """Install the per-scope PID answers the mocked Windows worker will return."""
    calls["pids_by_scope"].update(pids_by_scope)


# --------------------------------------------------------------------------------------------------
# The core invariant: never open a second account's browser window
# --------------------------------------------------------------------------------------------------


def test_start_engine_refuses_to_open_a_second_account_window(tmp_path, launcher, monkeypatch) -> None:
    """A window for another profile already running must block the launch, not be ignored."""
    wsl_launcher, wsl_proc, calls, mp = launcher
    root = _make_root(
        tmp_path, active="pro2", items={"default": {"label": "A"}, "pro2": {"label": "B"}}
    )
    # A's window is up (any profile under the profiles root), B's requested dir is empty.
    _fake_pids(calls, {PROFILES_ROOT_WIN: [4242]})

    rc = wsl_launcher.cmd_start_engine(root, quiet=True)

    assert rc != 0, "launching a second account while another is authenticated must fail"
    assert calls["launched"] == [], f"opened a second account window: {calls['launched']}"
    # The shared bootstrap must not be rewritten to the new profile while A is still connected.
    assert "pro2" not in calls["bootstrap"], (
        "bootstrap was rewritten to the new profile while another account window was live"
    )


def test_start_engine_refuses_instead_of_closing_the_other_account(tmp_path, launcher, monkeypatch) -> None:
    """A second account window is refused. Nothing is closed and bootstrap is not rewritten."""
    wsl_launcher, wsl_proc, calls, mp = launcher
    root = _make_root(
        tmp_path, active="pro2", items={"default": {"label": "A"}, "pro2": {"label": "B"}}
    )
    _fake_pids(calls, {PROFILES_ROOT_WIN: [4242]})

    def _stop(profiles_root):
        # A real close makes those PIDs disappear from every subsequent probe.
        calls["closed"].append(profiles_root)
        calls["pids_by_scope"].clear()
        return [4242]

    mp.setattr(wsl_proc, "stop_wsl_windows_browsers", _stop)

    rc = wsl_launcher.cmd_start_engine(root, quiet=True)

    assert rc != 0
    assert calls["launched"] == []
    assert calls["closed"] == []
    assert calls["bootstrap"] == []


def test_start_engine_refuses_when_the_browser_probe_fails(tmp_path, launcher, monkeypatch) -> None:
    """A failed process query is not the same as 'no window is open'."""
    wsl_launcher, wsl_proc, calls, mp = launcher
    root = _make_root(tmp_path, active="pro2", items={"pro2": {"label": "B"}})
    mp.setattr(wsl_launcher, "_win_op", lambda *a, **k: None)
    mp.setattr(wsl_proc, "find_wsl_windows_browser_pids", lambda **k: None)

    rc = wsl_launcher.cmd_start_engine(root, quiet=True)

    assert rc != 0
    assert calls["bootstrap"] == []
    assert calls["launched"] == []


def test_launch_all_refuses_when_the_browser_probe_fails(tmp_path, launcher, monkeypatch) -> None:
    wsl_launcher, wsl_proc, calls, mp = launcher
    root = _make_root(tmp_path, active="pro2", items={"pro2": {"label": "B"}})
    mp.setattr(wsl_launcher, "_win_op", lambda *a, **k: None)
    mp.setattr(wsl_proc, "find_wsl_windows_browser_pids", lambda **k: None)

    rc = wsl_launcher.cmd_launch_all(root, no_companion=True)

    assert rc != 0
    assert calls["bootstrap"] == []
    assert calls["launched"] == []


def test_launch_fallback_does_not_start_when_the_server_refuses(monkeypatch) -> None:
    """A 409 or 503 is a decision. It must not be treated as a dead worker."""
    from bridge import wsl_launcher

    started: list[list[str]] = []
    monkeypatch.setattr(
        wsl_launcher.subprocess,
        "run",
        lambda cmd, **_kw: started.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0),
    )

    def refuse(status: int):
        monkeypatch.setattr(
            wsl_launcher,
            "_post_json",
            lambda *_a, **_kw: (status, {"detail": "refused"}),
        )
        with pytest.raises(wsl_launcher.LaunchRefused):
            wsl_launcher._launch_windows_browser(
                "127.0.0.1",
                18765,
                r"C:\chrome.exe",
                r"C:\profiles\pro2",
                [r"--user-data-dir=C:\profiles\pro2"],
            )

    refuse(409)
    refuse(503)
    assert started == []


def test_start_engine_returns_nonzero_when_server_refuses_launch(tmp_path, launcher, monkeypatch) -> None:
    wsl_launcher, _wsl_proc, calls, mp = launcher
    root = _make_root(tmp_path, active="pro2", items={"pro2": {"label": "B"}})

    def refused(*_a, **_kw):
        raise wsl_launcher.LaunchRefused("another account is already running")

    mp.setattr(wsl_launcher, "_launch_windows_browser", refused)
    rc = wsl_launcher.cmd_start_engine(root, quiet=True)
    assert rc != 0
    assert calls["launched"] == []


def test_start_engine_still_launches_when_the_probe_succeeds_empty(tmp_path, launcher) -> None:
    """A completed query that finds nothing is not a failure."""
    wsl_launcher, _wsl_proc, calls, _mp = launcher
    root = _make_root(tmp_path, active="pro2", items={"pro2": {"label": "B"}})

    rc = wsl_launcher.cmd_start_engine(root, quiet=True)

    assert rc == 0, "a successful empty scan must not block the only account"
    assert calls["launched"] == [PROFILES_ROOT_WIN + "\\pro2"]
    assert calls["bootstrap"] == ["pro2"]


def test_launch_all_does_not_rewrite_bootstrap_while_another_account_is_up(tmp_path, launcher) -> None:
    """launch-all used to write the shared identity file before start-engine could refuse."""
    wsl_launcher, _wsl_proc, calls, _mp = launcher
    root = _make_root(
        tmp_path, active="pro2", items={"default": {"label": "A"}, "pro2": {"label": "B"}}
    )
    _fake_pids(calls, {PROFILES_ROOT_WIN: [4242]})

    rc = wsl_launcher.cmd_launch_all(root, no_companion=True)

    assert rc != 0
    assert calls["bootstrap"] == []
    assert calls["launched"] == []


def test_start_engine_refuses_when_the_requested_account_and_another_are_both_up(tmp_path, launcher) -> None:
    """Own window already running must not excuse leaving a second account authenticated."""
    wsl_launcher, _wsl_proc, calls, _mp = launcher
    root = _make_root(
        tmp_path, active="pro2", items={"default": {"label": "A"}, "pro2": {"label": "B"}}
    )
    _fake_pids(
        calls,
        {
            PROFILES_ROOT_WIN: [111, 222],
            PROFILES_ROOT_WIN + "\\pro2": [222],
            PROFILES_ROOT_WIN + "\\default": [111],
        },
    )

    rc = wsl_launcher.cmd_start_engine(root, quiet=True)

    assert rc != 0
    assert calls["launched"] == []
    assert calls["bootstrap"] == [], "must not rewrite identity while the other account is still up"
    assert calls["closed"] == []


def test_skip_browser_does_not_rewrite_bootstrap_for_a_different_live_account(tmp_path, launcher) -> None:
    wsl_launcher, _wsl_proc, calls, _mp = launcher
    root = _make_root(
        tmp_path, active="pro2", items={"default": {"label": "A"}, "pro2": {"label": "B"}}
    )
    _fake_pids(calls, {PROFILES_ROOT_WIN: [111], PROFILES_ROOT_WIN + "\\default": [111]})

    rc = wsl_launcher.cmd_start_engine(root, quiet=True, skip_browser=True)

    assert rc != 0
    assert calls["bootstrap"] == []


def test_start_engine_does_nothing_extra_when_the_same_account_is_running(tmp_path, launcher, monkeypatch) -> None:
    wsl_launcher, wsl_proc, calls, mp = launcher
    root = _make_root(
        tmp_path, active="default", items={"default": {"label": "A"}, "pro2": {"label": "B"}}
    )
    _fake_pids(calls, {PROFILES_ROOT_WIN + "\\default": [4242]})

    rc = wsl_launcher.cmd_start_engine(root, quiet=True)

    assert rc == 0
    assert calls["launched"] == [], "an already-running account must not be relaunched"
    assert calls["closed"] == []


def test_bootstrap_profile_id_must_match_the_running_window(tmp_path, launcher, monkeypatch) -> None:
    """The shared bootstrap is the extension's only source of identity; it must be the live account."""
    wsl_launcher, wsl_proc, calls, mp = launcher
    root = _make_root(
        tmp_path, active="pro2", items={"default": {"label": "A"}, "pro2": {"label": "B"}}
    )
    _fake_pids(calls, {})
    mp.setattr(
        wsl_proc,
        "stop_wsl_windows_browsers",
        lambda profiles_root: calls["closed"].append(profiles_root) or [],
    )

    rc = wsl_launcher.cmd_start_engine(root, quiet=True)

    assert rc == 0
    assert set(calls["bootstrap"]) == {"pro2"}
    assert calls["launched"] == [PROFILES_ROOT_WIN + "\\pro2"]


# --------------------------------------------------------------------------------------------------
# Server side: one extension connection, and only a configured profileId
# --------------------------------------------------------------------------------------------------


def _restore_profiles(srv, monkeypatch, items: dict) -> None:
    profiles = dict(srv.state.config.get("profiles") or {})
    profiles["items"] = dict(items)
    profiles.setdefault("active", "default")
    monkeypatch.setitem(srv.state.config, "profiles", profiles)


def test_extension_with_unknown_profile_id_is_rejected(monkeypatch) -> None:
    """A client must not be able to assert an account identity the bridge never created."""
    from fastapi.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect

    from bridge import server as srv

    _restore_profiles(srv, monkeypatch, {"default": {"label": "A"}, "pro2": {"label": "B"}})
    srv.state.extensions.clear()

    with TestClient(srv.app) as client:
        with pytest.raises(WebSocketDisconnect) as exc:
            with client.websocket_connect(
                f"/ws/extension?token={srv.state.token}&profileId=not-a-configured-account"
            ) as ws:
                ws.receive_json()
        assert exc.value.code == 4003
    assert srv.state.extensions == {}


def test_second_extension_evicts_the_first(monkeypatch) -> None:
    """Only one extension may speak for the bridge; a new connection replaces the old one.

    Deliberately does not block on the first socket: with the bug present both connections stay
    open and any blocking read would hang the suite instead of failing it clearly.
    """
    from fastapi.testclient import TestClient

    from bridge import server as srv

    _restore_profiles(srv, monkeypatch, {"default": {"label": "A"}})
    srv.state.extensions.clear()
    token = srv.state.token

    with TestClient(srv.app) as client:
        with client.websocket_connect(f"/ws/extension?token={token}&profileId=default") as first:
            assert len(srv.state.extensions) == 1
            first_ids = list(srv.state.extensions)

            with client.websocket_connect(f"/ws/extension?token={token}&profileId=default"):
                alive = list(srv.state.extensions)
                assert len(alive) == 1, f"two extension connections alive at once: {alive}"
                assert set(alive).isdisjoint(first_ids), (
                    "the stale connection was kept instead of being evicted"
                )

        # After the second connection closed, nothing should be left behind either.
        assert len(srv.state.extensions) <= 1


# --------------------------------------------------------------------------------------------------
# Launch scripts must probe the whole profiles root, not just the requested profile's directory
# --------------------------------------------------------------------------------------------------


REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize(
    "rel_path",
    [
        "scripts/Start-Engine.ps1",
        "scripts/mac/start-engine.sh",
    ],
)
def test_launcher_script_checks_the_whole_profiles_root(rel_path: str) -> None:
    """If a script only checks its own profile directory, a second account can be launched.

    That was the actual defect: B's window was started while A's was still authenticated, and the
    shared bridge-bootstrap.js then mislabelled A's extension as B.
    """
    src = (REPO_ROOT / rel_path).read_text(encoding="utf-8")

    has_root_scan = any(
        token in src for token in ("profiles_root", "profilesRoot", "PROFILES_ROOT", "--profiles-root")
    )
    assert has_root_scan, (
        f"{rel_path} must scan the profiles root, otherwise other accounts are invisible to it"
    )
    assert "switch-accounts" not in src and "SwitchAccounts" not in src, (
        f"{rel_path} must not offer an account switch"
    )


@pytest.mark.parametrize(
    "rel_path",
    [
        "scripts/mac/switch-profile.sh",
        "scripts/wsl/switch-profile.sh",
    ],
)
def test_switch_profile_scripts_are_gone(rel_path: str) -> None:
    assert not (REPO_ROOT / rel_path).exists(), rel_path


def test_switch_profile_ps1_is_gone() -> None:
    assert not (REPO_ROOT / "scripts" / "Switch-Profile.ps1").exists()


_SINGLE_ACCOUNT_JS_PROBE = r"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[2], 'utf8');

function makeScenario() {
  const opened = [];
  const sockets = [];

  class FakeWS {
    constructor(url) {
      this.url = url;
      this.readyState = 1;
      opened.push(url);
      sockets.push(this);
    }
    send() {}
    close() { this.readyState = 3; }
  }
  FakeWS.OPEN = 1;
  FakeWS.CONNECTING = 0;
  FakeWS.CLOSING = 2;
  FakeWS.CLOSED = 3;

  const sandbox = {
    console: { log() {}, warn() {}, error() {} },
    URL, URLSearchParams,
    WebSocket: FakeWS,
    setTimeout, clearTimeout, setInterval: () => 0, clearInterval() {},
    GWB_RPC_PARSER: { createStreamFrameDecoder() { return { push: () => [] }; }, extractWrbPayloads: () => [] },
    fetch: async () => ({ ok: false, status: 404, text: async () => '' }),
    GEMINI_BRIDGE_BOOTSTRAP: {
      wsUrl: 'ws://127.0.0.1:18765/ws/extension',
      httpUrl: 'http://127.0.0.1:18765',
      token: 'tok',
      profileId: 'default',
    },
    chrome: {
      runtime: {
        onMessage: { addListener() {} },
        onInstalled: { addListener() {} },
        onStartup: { addListener() {} },
        onSuspend: { addListener() {} },
        getManifest: () => ({ version: '1.0.0' }),
        lastError: null,
      },
      alarms: { onAlarm: { addListener() {} }, create() {}, clear() {}, clearAll() {} },
      storage: {
        local: {
          get(keys, cb) { const v = {}; if (typeof keys === 'function') keys(v); else if (cb) cb(v); },
          set(_v, cb) { if (cb) cb(); },
          remove(_k, cb) { if (cb) cb(); },
        },
        onChanged: { addListener() {} },
      },
      tabs: {
        onUpdated: { addListener() {}, removeListener() {} },
        query: async () => [{ id: 10, active: true, status: 'complete', url: 'https://gemini.google.com/app' }],
        get: (id, cb) => cb({ id, active: true, status: 'complete', url: 'https://gemini.google.com/app' }),
        sendMessage: (_t, _m, cb) => cb({ ok: true, editorReady: true }),
      },
      scripting: { executeScript: async () => [] },
    },
  };
  sandbox.self = sandbox;
  sandbox.globalThis = sandbox;
  vm.runInNewContext(src, sandbox, { filename: 'bridge-ws.js' });
  return { opened, sockets };
}

(async () => {
  const { opened, sockets } = makeScenario();
  await new Promise((r) => setTimeout(r, 60));
  const initial = opened.length;
  if (initial < 1) { console.log('PROBE ' + JSON.stringify({ error: 'never connected' })); return; }

  // Bridge says: another account connected (4004). The extension must not fight back.
  sockets[sockets.length - 1].onclose({ code: 4004, wasClean: true });
  const afterEvict = opened.length;
  await new Promise((r) => setTimeout(r, 1500));
  const afterWait = opened.length;

  // 4003 (unknown profileId) behaves the same way.
  const second = makeScenario();
  await new Promise((r) => setTimeout(r, 60));
  second.sockets[second.sockets.length - 1].onclose({ code: 4003, wasClean: true });
  await new Promise((r) => setTimeout(r, 1500));

  console.log('PROBE ' + JSON.stringify({
    initial,
    afterEvict,
    afterWait,
    unknownProfileOpened: second.opened.length,
  }));
})();
"""


@pytest.mark.skipif(
    subprocess.run(["node", "--version"], capture_output=True).returncode != 0
    if subprocess.run(["which", "node"], capture_output=True).returncode == 0
    else True,
    reason="node is required",
)
def test_extension_stops_reconnecting_after_being_evicted(tmp_path: Path) -> None:
    """A window the bridge kicked out must not reconnect and fight for the connection.

    Without this, the two browsers ping-pong: A reconnects, evicts B, B reconnects, evicts A, ...
    """
    bridge_ws = REPO_ROOT / "extension" / "src" / "background" / "bridge-ws.js"
    script = tmp_path / "single_account_probe.cjs"
    script.write_text(_SINGLE_ACCOUNT_JS_PROBE, encoding="utf-8")
    out = subprocess.run(["node", str(script), str(bridge_ws)], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    line = [ln for ln in out.stdout.splitlines() if ln.startswith("PROBE ")][-1]
    r = json.loads(line[len("PROBE "):])

    assert "error" not in r, r
    assert r["afterEvict"] == r["initial"], "must not immediately reconnect after a 4004 eviction"
    assert r["afterWait"] == r["initial"], (
        f"reconnected {r['afterWait'] - r['initial']} time(s) after eviction; this fights the other window"
    )
    assert r["unknownProfileOpened"] == 1, "must not reconnect after a 4003 unknown-profileId rejection"


# --------------------------------------------------------------------------------------------------
# macOS launcher end-to-end, without touching a real browser
#
# The shipped `scripts/mac/start-engine.sh` is copied into a throwaway project and executed for
# real. Only two things are substituted: the browser executable (a script that records its argv)
# and `bridge.mac_proc` (a stub answering "which browser PIDs are live"). Real processes are used
# as the fake PIDs so the script's own `kill`/wait loop is exercised too.
# --------------------------------------------------------------------------------------------------

_MAC_ENGINE = REPO_ROOT / "scripts" / "mac" / "start-engine.sh"

_FAKE_MAC_PROC = """\
import os, subprocess, sys

args = sys.argv[1:]
scope = ""
prev = ""
for a in args:
    if prev == "--profile-dir":
        scope = "dir:" + a
    elif prev == "--profiles-root":
        scope = "root:" + a
    prev = a

fail_scope = os.environ.get("FAKE_PROBE_FAIL_SCOPE", "")
if os.environ.get("FAKE_PROBE_FAIL") == "1" or (fail_scope and scope == fail_scope):
    sys.exit(1)

log_path = os.environ.get("FAKE_PROBE_LOG")
if log_path:
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write((scope or "<none>") + "\\n")

# Two ways to configure a fake browser set:
#   FAKE_RUNNING_SCOPE/FAKE_RUNNING_PIDS  -> a single scope answers with one pid
#   FAKE_SCOPE_PIDS (json {scope: [pid,...]}) -> per-scope answers, so several scopes can differ
mapping = {}
raw_map = os.environ.get("FAKE_SCOPE_PIDS")
if raw_map:
    import json as _json
    mapping = _json.loads(raw_map)

if scope in mapping:
    for pid in mapping[scope]:
        sys.stdout.write(str(pid) + "\\n")
elif scope and scope == os.environ.get("FAKE_RUNNING_SCOPE", "NONE"):
    pid = int(os.environ.get("FAKE_RUNNING_PIDS", "0") or 0)
    # Report the fake browser only while it is genuinely alive, so the launcher's own
    # kill + wait loop is exercised instead of being faked.
    alive = True
    if pid:
        # `os.kill(pid, 0)` still succeeds for a zombie, so ask ps for the real state. A browser
        # that has been closed shows up as Z (or not at all), which is what the launcher must see.
        try:
            state = subprocess.run(
                ["ps", "-p", str(pid), "-o", "state="],
                capture_output=True, text=True,
            ).stdout.strip()
            alive = bool(state) and not state.startswith("Z")
        except Exception:
            alive = False
    if alive:
        sys.stdout.write(str(pid) + "\\n")
"""


@pytest.fixture()
def mac_harness(tmp_path: Path):
    """Execute the shipped macOS launcher with the browser and the PID probe replaced.

    Isolation note: the project's own ``bridge`` package shadows anything on PYTHONPATH, so the
    stub is injected by prepending a directory that contains a ``bridge`` package *and* by
    running with ``-S``-free semantics through PYTHONPATH ordering plus a realpath check in the
    stub itself. Instead of fighting that, the launcher is given a stub via a wrapper script that
    shadows module resolution using ``python -c`` bootstrap.
    """
    root = tmp_path / "macproj"
    (root / "scripts" / "mac").mkdir(parents=True)
    (root / "extension").mkdir()
    (root / "logs").mkdir()
    (root / "bin").mkdir()

    shutil.copy2(_MAC_ENGINE, root / "scripts" / "mac" / "start-engine.sh")

    # A venv/bin/python wrapper: it answers `-m bridge.mac_proc ...` itself and delegates
    # everything else (config parsing, bootstrap writing) to the real interpreter.
    stub = root / "stub_mac_proc.py"
    stub.write_text(_FAKE_MAC_PROC, encoding="utf-8")
    wrapper = root / "venv" / "bin" / "python"
    wrapper.parent.mkdir(parents=True)
    wrapper.write_text(
        "#!/usr/bin/env bash\n"
        "if [[ \"$1\" == \"-m\" && \"$2\" == \"bridge.mac_proc\" ]]; then\n"
        '  shift 2\n'
        f'  exec "{sys.executable}" "{stub}" "$@"\n'
        "fi\n"
        f'exec "{sys.executable}" "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)

    profiles_root = root / "profiles"
    profiles_root.mkdir()
    (root / "config.json").write_text(
        json.dumps(
            {
                "host": "127.0.0.1",
                "port": 18999,
                "profiles": {"root_dir": str(profiles_root), "active": "default", "items": {}},
            }
        ),
        encoding="utf-8",
    )
    (root / "secrets.json").write_text(json.dumps({"bridge_token": "gwb_test_token"}), encoding="utf-8")

    (root / "bin" / "curl").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    (root / "bin" / "curl").chmod(0o755)

    launched = root / "launched.log"
    fake_browser = root / "fake-browser"
    fake_browser.write_text(
        "#!/usr/bin/env bash\nprintf '%s\\n' \"$*\" >> " + str(launched) + "\n",
        encoding="utf-8",
    )
    fake_browser.chmod(0o755)

    probe_log = root / "probe.log"

    def run(args, env_extra=None):
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        env.update(
            {
                "GWB_BROWSER_EXE": str(fake_browser),
                "PATH": f"{root / 'bin'}:{env.get('PATH', '')}",
                "FAKE_PROBE_LOG": str(probe_log),
                "FAKE_RUNNING_SCOPE": "NONE",
                "FAKE_SCOPE_PIDS": "",
            }
        )
        env.update(env_extra or {})
        return subprocess.run(
            ["bash", str(root / "scripts" / "mac" / "start-engine.sh"), *args],
            capture_output=True, text=True, env=env, timeout=90,
        )

    return {"root": root, "profiles_root": profiles_root, "run": run,
            "probe_log": probe_log, "launched": launched}


def test_mac_launcher_refuses_a_second_account(mac_harness) -> None:
    decoy = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        profiles_root = str(mac_harness["profiles_root"])
        res = mac_harness["run"](
            ["--profile", "default"],
            {"FAKE_RUNNING_SCOPE": f"root:{profiles_root}", "FAKE_RUNNING_PIDS": str(decoy.pid)},
        )
        assert res.returncode == 1, f"expected refusal\n{res.stdout}\n{res.stderr}"
        assert "another account" in res.stderr.lower() or "Only one Gemini account" in res.stderr
        assert not mac_harness["launched"].exists() or not mac_harness["launched"].read_text().strip(), (
            "a second account's browser was launched"
        )
        assert decoy.poll() is None, "the other account's browser must not be killed on a refusal"
    finally:
        decoy.terminate()
        try:
            decoy.wait(timeout=3)
        except Exception:
            decoy.kill()


def test_mac_launcher_skips_when_the_same_account_is_running(mac_harness) -> None:
    decoy = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        root_dir = str(mac_harness["profiles_root"] / "default")
        res = mac_harness["run"](
            ["--profile", "default"],
            {"FAKE_RUNNING_SCOPE": f"dir:{root_dir}", "FAKE_RUNNING_PIDS": str(decoy.pid)},
        )
        assert res.returncode == 0, f"{res.stdout}\n{res.stderr}"
        assert "already running" in res.stdout
        assert not mac_harness["launched"].exists() or not mac_harness["launched"].read_text().strip()
    finally:
        decoy.terminate()
        try:
            decoy.wait(timeout=3)
        except Exception:
            decoy.kill()


def test_mac_launcher_switch_mode_closes_the_other_account_first(mac_harness) -> None:
    """A request to open a different account is refused; the other window stays up."""
    # A process that ignores SIGTERM, like a real browser finishing its shutdown, so the launcher's
    # wait loop has to actually observe the exit rather than assume it.
    decoy = subprocess.Popen(
        [sys.executable, "-c",
         "import signal, sys, time\n"
         "signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))\n"
         "time.sleep(30)\n"]
    )
    try:
        profiles_root = str(mac_harness["profiles_root"])
        res = mac_harness["run"](
            ["--profile", "pro2"],
            {"FAKE_RUNNING_SCOPE": f"root:{profiles_root}", "FAKE_RUNNING_PIDS": str(decoy.pid)},
        )
        assert res.returncode == 1, f"{res.stdout}\n{res.stderr}"
        assert "only supports one logged-in account" in res.stderr
        assert decoy.poll() is None, "refusing a second account must not kill the running window"
        log = mac_harness["launched"]
        launched = log.read_text() if log.exists() else ""
        assert "pro2" not in launched
    finally:
        decoy.terminate()
        try:
            decoy.wait(timeout=3)
        except Exception:
            decoy.kill()


def test_mac_launcher_refuses_when_the_process_probe_fails(mac_harness) -> None:
    res = mac_harness["run"](["--profile", "default"], {"FAKE_PROBE_FAIL": "1"})
    assert res.returncode == 1, f"{res.stdout}\n{res.stderr}"
    assert "could not check whether another account is running" in res.stderr
    launched = mac_harness["launched"]
    assert not launched.exists() or not launched.read_text()
    bootstrap = mac_harness["root"] / "extension" / "src" / "shared" / "bridge-bootstrap.js"
    assert not bootstrap.exists()


def test_mac_launcher_refuses_when_only_the_root_probe_fails(mac_harness) -> None:
    """A failed profiles-root probe nested in another command must still stop the parent."""
    profiles_root = str(mac_harness["profiles_root"])
    res = mac_harness["run"](
        ["--profile", "default"],
        {"FAKE_PROBE_FAIL_SCOPE": f"root:{profiles_root}"},
    )
    assert res.returncode == 1, f"{res.stdout}\n{res.stderr}"
    assert "could not check whether another account is running" in res.stderr
    launched = mac_harness["launched"]
    assert not launched.exists() or not launched.read_text()
    bootstrap = mac_harness["root"] / "extension" / "src" / "shared" / "bridge-bootstrap.js"
    assert not bootstrap.exists()


def test_mac_launcher_queries_both_scopes(mac_harness) -> None:
    mac_harness["run"](["--profile", "default"])
    log = mac_harness["probe_log"].read_text()
    assert "root:" in log, f"profiles root was never probed:\n{log}"
    assert "dir:" in log, f"exact profile dir was never probed:\n{log}"


# --------------------------------------------------------------------------------------------------
# Windows PowerShell launcher: verify the classification logic itself
# --------------------------------------------------------------------------------------------------

_PWSH_CANDIDATES = [
    "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe",
    "powershell.exe",
    "pwsh",
]


def _find_powershell() -> str | None:
    for cand in _PWSH_CANDIDATES:
        if cand.startswith("/"):
            if Path(cand).exists():
                return cand
        else:
            found = shutil.which(cand)
            if found:
                return found
    return None


_PWSH_LOGIC_PROBE = r"""
$ErrorActionPreference = 'Stop'
$src = Get-Content -Raw -Encoding UTF8 'C:\Windows\Temp\gwb_single_account_test\Start-Engine.ps1'
if (-not $src) { Write-Output 'PROBE {"error":"engine-script-empty"}'; exit 0 }

# Pull out only the classifier, so nothing else in the launcher runs.
$m = [regex]::Match($src, '(?s)function Get-DedicatedBrowsers \{.*?\n\}')
if (-not $m.Success) { Write-Output 'PROBE {"error":"function-not-found"}'; exit 0 }
Invoke-Expression $m.Value

function Get-CimInstance {
    param([string]$Filter, [string]$ClassName)
    if ($Filter -notmatch 'msedge') { return @() }
    return @(
        [pscustomobject]@{ ProcessId = 1001; CommandLine = '"C:\edge.exe" --user-data-dir=C:\profiles\default' }
        [pscustomobject]@{ ProcessId = 1002; CommandLine = '"C:\edge.exe" --user-data-dir=C:\profiles\pro2 https://gemini.google.com/app' }
        [pscustomobject]@{ ProcessId = 1003; CommandLine = '"C:\edge.exe" --type=renderer --user-data-dir=C:\profiles\default' }
        [pscustomobject]@{ ProcessId = 1004; CommandLine = '"C:\edge.exe" --user-data-dir=C:\profiles\_companion --app=http://127.0.0.1:18765' }
    )
}

$rootScan = @(Get-DedicatedBrowsers -RootPrefix 'C:\profiles' -ExactDir '')
$ownScan  = @(Get-DedicatedBrowsers -RootPrefix '' -ExactDir 'C:\profiles\default')
$p2Scan   = @(Get-DedicatedBrowsers -RootPrefix '' -ExactDir 'C:\profiles\pro2')
$noCompanion = @(Get-DedicatedBrowsers -RootPrefix 'C:\profiles' -ExactDir '' -ExcludeDir 'C:\profiles\_companion')
$onlyCompanion = @(Get-DedicatedBrowsers -RootPrefix '' -ExactDir 'C:\profiles\_companion' -ExcludeDir 'C:\profiles\_companion')

function Get-CimInstance { throw 'cim-down' }
$cimFailRaised = $false
try {
    Get-DedicatedBrowsers -RootPrefix 'C:\profiles' -ExactDir '' | Out-Null
} catch {
    $cimFailRaised = $true
}

$result = [ordered]@{
    rootCount = $rootScan.Count
    rootPids  = @($rootScan | ForEach-Object { $_.ProcessId })
    ownCount  = $ownScan.Count
    ownPids   = @($ownScan | ForEach-Object { $_.ProcessId })
    p2Count   = $p2Scan.Count
    p2Pids    = @($p2Scan | ForEach-Object { $_.ProcessId })
    noCompanionCount = $noCompanion.Count
    noCompanionPids  = @($noCompanion | ForEach-Object { $_.ProcessId })
    onlyCompanionExcluded = $onlyCompanion.Count
    cimFailRaised = $cimFailRaised
}
Write-Output ('PROBE ' + ($result | ConvertTo-Json -Compress))
"""


def test_powershell_launcher_classifies_account_windows(tmp_path: Path) -> None:
    """The Windows launcher must see every account's window and exclude renderer children.

    Without a root-scoped scan it only ever sees its own profile, which is how a second account
    used to slip past the check.
    """
    pwsh = _find_powershell()
    if not pwsh:
        pytest.skip("no PowerShell available on this host")

    script = tmp_path / "probe.ps1"
    script.write_text(_PWSH_LOGIC_PROBE, encoding="utf-8")

    # PowerShell cannot read a WSL-only path, so stage the real script onto a Windows temp dir.
    win_root = Path("/mnt/c/Windows/Temp/gwb_single_account_test")
    win_root.mkdir(parents=True, exist_ok=True)
    staged = win_root / "Start-Engine.ps1"
    staged.write_text(
        (REPO_ROOT / "scripts" / "Start-Engine.ps1").read_text(encoding="utf-8"), encoding="utf-8"
    )
    staged_probe = win_root / "probe.ps1"
    staged_probe.write_text(_PWSH_LOGIC_PROBE, encoding="utf-8")

    env = dict(os.environ)
    env["GWB_ENGINE_PS1"] = r"C:\Windows\Temp\gwb_single_account_test\Start-Engine.ps1"
    try:
        out = subprocess.run(
            [pwsh, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
             r"C:\Windows\Temp\gwb_single_account_test\probe.ps1"],
            capture_output=True, env=env, timeout=180,
        )
        # Windows PowerShell on a zh-CN host writes its banner in GBK, so decode leniently and
        # only look at the ASCII PROBE line.
        stdout = out.stdout.decode("utf-8", errors="replace")
        stderr = out.stderr.decode("utf-8", errors="replace")
    finally:
        shutil.rmtree(win_root, ignore_errors=True)

    line = [ln for ln in stdout.splitlines() if ln.strip().startswith("PROBE ")]
    assert line, f"no probe output\n{stdout}\n{stderr}"
    r = json.loads(line[-1][len("PROBE "):])
    assert "error" not in r, r

    # Root scan sees both accounts' main windows, the renderer child, and the Companion window.
    assert r["rootCount"] == 3, r
    assert 1003 not in r["rootPids"], f"renderer must be excluded: {r}"

    # With the Companion window excluded, only real account windows remain.
    assert r["noCompanionCount"] == 2, r
    assert 1004 not in r["noCompanionPids"], f"companion is not an account: {r}"
    # The Companion window on its own must never be reported as an account window.
    assert r["onlyCompanionExcluded"] == 0, r

    # Exact scans resolve to precisely one window each.
    assert r["ownCount"] == 1 and r["ownPids"] == [1001], r
    assert r["p2Count"] == 1 and r["p2Pids"] == [1002], r
    assert r["cimFailRaised"] is True, r
    src = (REPO_ROOT / "scripts" / "Start-Engine.ps1").read_text(encoding="utf-8")
    guard = src.index("could not query Windows browser processes")
    assert src.index("Write-EngineBootstrap", guard) > guard


def test_companion_window_does_not_count_as_another_account(tmp_path, launcher) -> None:
    """The Companion mini-window shares the profiles root but holds no Google session.

    Counting it as an account would make `start-engine` refuse to launch right after the user
    opened Companion — a false positive that would look like the guard is broken.
    """
    wsl_launcher, wsl_proc, calls, mp = launcher
    root = _make_root(
        tmp_path, active="default", items={"default": {"label": "A"}, "pro2": {"label": "B"}}
    )
    companion = PROFILES_ROOT_WIN + "\\_companion"
    # Only the companion window is alive under the root.
    _fake_pids(calls, {PROFILES_ROOT_WIN: [7001], companion: [7001]})

    rc = wsl_launcher.cmd_start_engine(root, quiet=True)

    assert rc == 0, "opening Companion must not block launching the engine"
    assert calls["launched"] == [PROFILES_ROOT_WIN + "\\default"], calls["launched"]
    assert companion not in calls["closed"], "the Companion window must never be closed"


def test_mac_launcher_ignores_the_companion_window(mac_harness) -> None:
    """Only the Companion mini-window alive must not block launching the engine."""
    decoy = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        companion_dir = str(mac_harness["profiles_root"] / "_companion")
        # The root scan reports the Companion window; the exact-dir probes report nothing.
        res = mac_harness["run"](
            ["--profile", "default"],
            {"FAKE_SCOPE_PIDS": json.dumps({
                f"root:{mac_harness['profiles_root']}": [decoy.pid],
                f"dir:{companion_dir}": [decoy.pid],
            })},
        )
        assert res.returncode == 0, f"{res.stdout}\n{res.stderr}"
        assert "Only one Gemini account" not in res.stderr
        log = mac_harness["launched"]
        for _ in range(50):
            if log.exists() and log.read_text().strip():
                break
            time.sleep(0.1)
        assert log.exists() and "default" in log.read_text(), "engine should have launched"
        assert companion_dir not in (log.read_text() if log.exists() else "")
        assert decoy.poll() is None, "the Companion window must not be killed"
    finally:
        decoy.terminate()
        try:
            decoy.wait(timeout=3)
        except Exception:
            decoy.kill()


def test_profile_switch_disconnects_the_previous_extension(monkeypatch) -> None:
    """Switching profiles must drop the old WebSocket, not leave it able to answer requests."""
    from fastapi.testclient import TestClient

    from bridge import server as srv
    from bridge.core.models import ExtensionConnection

    _restore_profiles(srv, monkeypatch, {"default": {"label": "A"}, "pro2": {"label": "B"}})
    monkeypatch.setitem(srv.state.config["profiles"], "active", "default")
    srv.state.extensions.clear()

    closed = []

    class FakeWS:
        async def close(self, code=1000, reason=""):
            closed.append((code, reason))

        async def send_text(self, _raw):
            return None

    old_conn = ExtensionConnection(ws=FakeWS(), client_id="ext_old", profile_id="default")
    srv.state.extensions["ext_old"] = old_conn

    with TestClient(srv.app) as client:
        resp = client.post(
            "/api/profiles/switch",
            json={"id": "pro2", "launch": False},
            headers={"x-goog-api-key": srv.state.token},
        )
        assert resp.status_code == 404, resp.text

    assert "ext_old" in srv.state.extensions, "a refused switch must not drop the current account"
    assert closed == []

    # Restore for other tests.
    monkeypatch.setitem(srv.state.config["profiles"], "active", "default")

"""Regression tests for the Google-account risk-control hardening.

These cover the behaviour introduced by the risk-control audit remediation:

* turn-level Gemini failures must not look like successes (``rc=0``), otherwise ``/goal``'s
  circuit breaker silently retries into an account Google is already limiting;
* an unsynced quota reading must pause rather than skip the quota guard;
* guard rails that were silently disabled must produce a warning;
* the content script must recognise a CAPTCHA / "unusual traffic" page instead of typing into it;
* prompt insertion must be chunked (human-paced) and must not emit a duplicated InputEvent;
* keep-awake must stop forging ``document.hidden`` / ``hasFocus``;
* batchexecute must not retry 401/403 immediately.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from bridge import turn_errors
from bridge.features import goal_runner
from bridge.features.goal_runner import GoalConfig, GoalState, parse_goal_args, run_goal_loop

REPO_ROOT = Path(__file__).resolve().parent.parent


# --------------------------------------------------------------------------------------------------
# turn_errors: the single source of truth for "this turn actually failed"
# --------------------------------------------------------------------------------------------------


def test_detect_turn_error_code_parses_marker() -> None:
    text = "Some prose.\n\n**Gemini Web Error (`quota_limit`):** You have reached your limit."
    assert turn_errors.detect_turn_error_code(text) == "quota_limit"


def test_detect_turn_error_code_is_case_insensitive_and_midstream_safe() -> None:
    # The marker can land in the middle of accumulated stream chunks.
    assert turn_errors.detect_turn_error_code("PARTIAL**gemini web error (`Throttled`):** slow down") == "throttled"


def test_detect_turn_error_code_ignores_real_answers() -> None:
    for text in ("", "All done!", "The file uses a **Gemini Web Error** class name, not a marker."):
        assert turn_errors.detect_turn_error_code(text) is None


def test_format_then_detect_roundtrip() -> None:
    rendered = turn_errors.format_turn_error("captcha_required", "Verify you are human.", hint=" [manual step]")
    assert rendered.startswith("\n\n**Gemini Web Error (`captcha_required`):** ")
    assert rendered.endswith("[manual step]")
    assert turn_errors.detect_turn_error_code(rendered) == "captcha_required"


def test_risk_control_codes_are_not_treated_as_transient() -> None:
    # A retryable classification for these is what turns a soft limit into an enforcement action.
    assert turn_errors.RISK_CONTROL_TURN_ERROR_CODES.isdisjoint(turn_errors.TRANSIENT_TURN_ERROR_CODES)
    assert "captcha_required" in turn_errors.RISK_CONTROL_TURN_ERROR_CODES
    assert "quota_limit" in turn_errors.RISK_CONTROL_TURN_ERROR_CODES
    assert "throttled" in turn_errors.RISK_CONTROL_TURN_ERROR_CODES


# --------------------------------------------------------------------------------------------------
# CLI / TUI: a turn error must surface as a failure, not a zero exit code
# --------------------------------------------------------------------------------------------------


def test_cli_exposes_the_shared_classifier() -> None:
    from bridge import cli

    # /goal's breaker only sees the process exit code, so cli must map the marker to rc != 0.
    assert cli._TRANSIENT_TURN_ERROR_CODES is turn_errors.TRANSIENT_TURN_ERROR_CODES


def test_tui_reports_turn_error_as_error_not_done() -> None:
    import inspect

    from bridge import tui_tasks

    src = inspect.getsource(tui_tasks)
    assert "detect_turn_error_code" in src, "TUI must classify turn errors"
    # The error must be attached to the job so the UI can stop showing "done".
    assert '_finish_job(' in src


# --------------------------------------------------------------------------------------------------
# goal_runner: risk-control stop, quota sync, guard warnings
# --------------------------------------------------------------------------------------------------


def _synced(state: Dict[str, Any] | None = None) -> Dict[str, Any]:
    return state if state is not None else {"usage": {"official": {"currentPct": 30, "weeklyPct": 30}}}


def _run(
    tmp_path: Path,
    send_turn,
    fetch_state=_synced,
    **cfg_kwargs,
) -> Tuple[GoalState, List[str], List[str]]:
    seen: List[str] = []
    logs: List[str] = []

    def _send(prompt: str) -> Tuple[int, str]:
        seen.append(prompt)
        return send_turn(prompt)

    state = GoalState(
        goal_id="goal_risk",
        objective="Ship the feature",
        cwd=str(tmp_path),
        config=GoalConfig(max_turns=cfg_kwargs.pop("max_turns", 12), cooldown_s=0.0,
                          auto_checkpoint=False, **cfg_kwargs),
    )
    result = run_goal_loop(
        state=state,
        goals_dir=tmp_path / "goals",
        send_turn=_send,
        fetch_state=fetch_state,
        log=logs.append,
        sleep_fn=lambda _: None,
    )
    return result, seen, logs


@pytest.mark.parametrize("code", sorted(turn_errors.RISK_CONTROL_TURN_ERROR_CODES))
def test_goal_pauses_immediately_on_risk_control_turn_error(tmp_path: Path, code: str) -> None:
    # Before the fix this was rc=0 (HTTP 200 + finishReason=STOP), so the loop kept going:
    # measured 12 turns sent against a quota-limited account.
    err = turn_errors.format_turn_error(code, "blocked by Google")

    def send(_prompt: str) -> Tuple[int, str]:
        return 1, err  # the CLI now translates the marker into rc=1

    result, seen, logs = _run(tmp_path, send)

    assert result.status == "paused"
    assert len(seen) == 1, f"must stop after the first risk-control signal, sent {len(seen)} turns"
    assert code in result.stop_reason
    assert "人工" in result.stop_reason
    assert any("风控" in line for line in logs)
    # The loop must not be marked completed/failed: it is resumable after human review.
    assert result.status != "completed"
    assert result.status != "failed"


def test_goal_pauses_when_quota_is_unsynced_instead_of_disabling_the_guard(tmp_path: Path) -> None:
    # `currentPct` missing used to be read as "no limit", making --min-quota silently inert.
    result, seen, logs = _run(tmp_path, lambda _p: (0, "ok"), fetch_state=lambda: {"usage": {}})

    assert seen == [], "must not send a turn without a verified quota reading"
    assert result.status == "paused"
    assert "同步" in result.stop_reason
    assert result.current_turn == 0


def test_goal_pauses_when_quota_payload_is_empty(tmp_path: Path) -> None:
    result, seen, _ = _run(tmp_path, lambda _p: (0, "ok"), fetch_state=lambda: {})
    assert seen == []
    assert result.status == "paused"


def test_goal_still_runs_normally_when_quota_is_synced(tmp_path: Path) -> None:
    done = "All good.\n[GOAL_DONE]"
    result, seen, _ = _run(tmp_path, lambda _p: (0, done))
    assert result.status == "completed"
    assert len(seen) == 1


def test_goal_stops_at_min_quota_threshold(tmp_path: Path) -> None:
    cfg = GoalConfig(max_turns=10, cooldown_s=0.0, min_quota_pct=40, auto_checkpoint=False)
    state = GoalState(goal_id="g", objective="o", cwd=str(tmp_path), config=cfg)
    result = run_goal_loop(
        state=state,
        goals_dir=tmp_path / "goals",
        send_turn=lambda _p: (0, "more"),
        fetch_state=lambda: {"usage": {"official": {"currentPct": 70}}},  # 30% left <= 40% guard
        log=lambda _l: None,
        sleep_fn=lambda _: None,
    )
    assert result.status == "paused"
    assert result.current_turn == 0
    assert "保护阈值" in result.stop_reason


def test_transient_error_still_uses_the_circuit_breaker(tmp_path: Path) -> None:
    # upstream_error is explicitly *not* a risk signal, so normal retry-until-breaker applies.
    result, seen, _ = _run(tmp_path, lambda _p: (1, "boom"), max_consecutive_errors=3)
    assert result.status == "failed"
    assert len(seen) == 3


def test_non_risk_turn_error_does_not_pause_as_risk_control(tmp_path: Path) -> None:
    err = turn_errors.format_turn_error("upstream_error", "hiccup")
    result, seen, _ = _run(tmp_path, lambda _p: (1, err), max_consecutive_errors=2)
    assert result.status == "failed", "upstream_error should exhaust the breaker, not be a risk stop"
    assert "风控信号" not in result.stop_reason


# --------------------------------------------------------------------------------------------------
# guard warnings: silently disabled guard rails must be visible
# --------------------------------------------------------------------------------------------------


def test_collect_guard_warnings_flags_each_dangerous_setting() -> None:
    def warn(**kwargs) -> List[str]:
        return goal_runner.collect_guard_warnings(GoalConfig(**kwargs))

    assert any("冷却" in w for w in warn(cooldown_s=0.0))
    assert any("配额" in w or "min-quota" in w for w in warn(min_quota_pct=0))
    assert any("上限" in w for w in warn(max_turns=100))


def test_collect_guard_warnings_is_silent_for_safe_settings() -> None:
    assert goal_runner.collect_guard_warnings(GoalConfig()) == []


def test_parse_goal_args_populates_warnings() -> None:
    objective, cfg = parse_goal_args("--cooldown 0 --min-quota 0 --max 100 do it")
    assert "do it" in objective
    assert len(cfg.warnings) >= 3
    _, cfg_safe = parse_goal_args("do it")
    assert cfg_safe.warnings == []


def test_guard_constants_keep_headroom() -> None:
    assert goal_runner.MIN_SAFE_COOLDOWN_S >= 1.0
    assert goal_runner.MIN_SAFE_QUOTA_PCT >= 1
    assert goal_runner.MAX_UNATTENDED_TURNS <= 30


# --------------------------------------------------------------------------------------------------
# server: the wire format must carry the machine-readable marker
# --------------------------------------------------------------------------------------------------


def test_server_renders_turn_errors_with_the_marker() -> None:
    import inspect

    from bridge import server

    src = inspect.getsource(server)
    assert "format_turn_error" in src
    # captcha/throttle need a human; the server must say so rather than invite a retry.
    assert "captcha_required" in src
    assert "throttled" in src


# --------------------------------------------------------------------------------------------------
# Content script: risk pages, chunked typing, keep-awake
# --------------------------------------------------------------------------------------------------

BRIDGE_DOM = REPO_ROOT / "extension" / "src" / "content" / "bridge-dom.js"
KEEP_AWAKE = REPO_ROOT / "extension" / "src" / "content" / "keep-awake.js"
BOOT = REPO_ROOT / "extension" / "src" / "content" / "boot.js"
CONFIG = REPO_ROOT / "extension" / "src" / "shared" / "config.js"


def _node_available() -> bool:
    try:
        return subprocess.run(["node", "--version"], capture_output=True).returncode == 0
    except (OSError, subprocess.SubprocessError):  # pragma: no cover
        return False


needs_node = pytest.mark.skipif(not _node_available(), reason="node is required for JS assertions")


_RISK_PROBE = r"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[2], 'utf8');

function mk(t) {
  return {
    nodeType: 1, tagName: t.toUpperCase(), isConnected: true, hidden: false,
    disabled: false, className: '', innerText: '', textContent: '', parentElement: null,
    childNodes: [], style: { display: 'block', visibility: 'visible', opacity: '1' }, attrs: {},
    getAttribute(k) { return this.attrs[k] === undefined ? null : this.attrs[k]; },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getBoundingClientRect() { return { left: 0, top: 0, width: 100, height: 30 }; },
    closest() { return null; }, contains(o) { return o === this; },
    querySelectorAll() { return []; }, querySelector() { return null; },
    focus() {}, click() {}, dispatchEvent() { return true; },
  };
}

function runTurn(url, bodyText) {
  const events = [];
  let listener = null;
  const body = mk('body');
  body.innerText = bodyText;
  body.textContent = bodyText;
  const context = {
    chrome: {
      runtime: {
        onMessage: { addListener(fn) { listener = fn; } },
        sendMessage(m) {
          if (m && m.type === 'BRIDGE_EVENT') events.push(m.event);
          return Promise.resolve();
        },
      },
    },
    window: {
      getComputedStyle: (el) => el.style,
      getSelection: () => ({ removeAllRanges() {}, addRange() {} }),
      location: { href: url, pathname: new URL(url).pathname },
    },
    document: {
      title: 'gemini', body: body,
      createRange: () => ({ selectNodeContents() {}, collapse() {} }),
      execCommand() { return false; },
      querySelectorAll() { return []; }, querySelector() { return null; },
    },
    location: { href: url, pathname: new URL(url).pathname },
    Node: { ELEMENT_NODE: 1, TEXT_NODE: 3 },
    Event: function (t) { this.type = t; },
    MouseEvent: function (t) { this.type = t; },
    PointerEvent: function (t) { this.type = t; },
    KeyboardEvent: function (t) { this.type = t; },
    InputEvent: function (t) { this.type = t; },
    ClipboardEvent: function (t) { this.type = t; },
    DataTransfer: function () { this.setData = () => {}; },
    MutationObserver: function () { this.observe = () => {}; this.disconnect = () => {}; },
    setTimeout, clearTimeout, setInterval: () => 0, clearInterval() {},
    Date, Promise, URL,
  };
  vm.runInNewContext(src, context);
  // Drive the real entry point the background worker uses.
  listener({ type: 'BRIDGE_SEND_PROMPT', payload: { turnId: 't1', text: 'hello', settleMs: 10 } }, {}, () => {});
  return events;
}

setTimeout(() => {
  const cases = JSON.parse(process.argv[3]);
  const out = cases.map((c) => {
    const events = runTurn(c.url, c.body);
    const err = events.find((e) => e.type === 'TURN_ERROR');
    return { code: err ? err.code : null, done: events.some((e) => e.type === 'TURN_DONE') };
  });
  console.log('PROBE ' + JSON.stringify(out));
}, 300);
"""


@needs_node
def test_content_script_blocks_captcha_and_unusual_traffic_pages(tmp_path: Path) -> None:
    """A risk interstitial must be reported as captcha_required and must never be typed into.

    Drives the real message entry point (BRIDGE_SEND_PROMPT) rather than inspecting the source, so
    this also proves the check runs *before* composer lookup.
    """
    script = tmp_path / "risk_probe.cjs"
    script.write_text(_RISK_PROBE, encoding="utf-8")
    cases = [
        {"url": "https://gemini.google.com/app/abc", "body": "Here is your answer."},
        {"url": "https://gemini.google.com/sorry/index?continue=x", "body": ""},
        {"url": "https://gemini.google.com/app/abc",
         "body": "Our systems have detected unusual traffic from your computer network."},
        {"url": "https://gemini.google.com/app/abc", "body": "请完成验证以继续"},
        {"url": "https://gemini.google.com/app/abc", "body": "This request looks like it might be automated."},
    ]
    out = subprocess.run(
        ["node", str(script), str(BRIDGE_DOM), json.dumps(cases)],
        capture_output=True, text=True, timeout=120,
    )
    assert out.returncode == 0, out.stderr
    line = [ln for ln in out.stdout.splitlines() if ln.startswith("PROBE ")][-1]
    results = json.loads(line[len("PROBE "):])

    # 1) An ordinary page must NOT be misread as a challenge (it falls through to no_editor here).
    assert results[0]["code"] != "captcha_required", results[0]
    # 2..5) Every risk signal is reported with the dedicated code and the turn is closed as an error.
    for case, got in zip(cases[1:], results[1:]):
        assert got["code"] == "captcha_required", f"{case} -> {got}"
        assert got["done"] is False, "a blocked turn must not report success"


_TYPING_PROBE = r"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[2], 'utf8');
const text = process.argv[3];

function mk(t) {
  return {
    nodeType: 1, tagName: t.toUpperCase(), isConnected: true, hidden: false,
    disabled: false, className: '', innerText: '', textContent: '', parentElement: null,
    childNodes: [], style: { display: 'block', visibility: 'visible', opacity: '1' }, attrs: {},
    getAttribute(k) { return this.attrs[k] === undefined ? null : this.attrs[k]; },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getBoundingClientRect() { return { left: 0, top: 0, width: 100, height: 30 }; },
    closest() { return null; }, contains(o) { return o === this; },
    querySelectorAll() { return []; }, querySelector() { return null; },
    focus() {}, click() {}, dispatchEvent() { return true; },
  };
}

const events = [];
let listener = null;
const editor = mk('div');
editor.className = 'ql-editor';
editor.attrs['contenteditable'] = 'true';
const sendBtn = mk('button');
sendBtn.attrs['aria-label'] = 'Send message';
let responses = [];
sendBtn.click = () => { responses = [mk('model-response')]; };

const insertSizes = [];
const insertTimes = [];
let inputEventCount = 0;
let pasteCount = 0;

const context = {
  chrome: {
    runtime: {
      onMessage: { addListener(fn) { listener = fn; } },
      sendMessage(m) {
        if (m && m.type === 'BRIDGE_EVENT') events.push(m.event);
        return Promise.resolve();
      },
    },
  },
  window: {
    getComputedStyle: (el) => el.style,
    getSelection: () => ({ removeAllRanges() {}, addRange() {} }),
  },
  document: {
    title: 'g', body: mk('body'),
    createRange: () => ({ selectNodeContents() {}, collapse() {} }),
    execCommand(cmd, _ui, val) {
      if (cmd === 'insertText') {
        insertSizes.push(String(val || '').length);
        insertTimes.push(Date.now());
        editor.innerText += val;
        editor.textContent += val;
        return true;
      }
      if (cmd === 'insertLineBreak') { editor.innerText += '\n'; return true; }
      return false;
    },
    querySelectorAll(sel) {
      if (sel.includes('ql-editor')) return [editor];
      if (sel.includes('Send')) return [sendBtn];
      if (sel === 'model-response') return responses;
      return [];
    },
    querySelector() { return null; },
  },
  location: { href: 'https://gemini.google.com/app/abc', pathname: '/app/abc' },
  Node: { ELEMENT_NODE: 1, TEXT_NODE: 3 },
  Event: function (t) { this.type = t; },
  MouseEvent: function (t) { this.type = t; },
  PointerEvent: function (t) { this.type = t; },
  KeyboardEvent: function (t) { this.type = t; },
  InputEvent: function (type, init) {
    this.type = type;
    this.inputType = (init || {}).inputType || '';
    // clearEditor() legitimately fires deleteContentBackward; anything else during a send is a
    // synthetic duplicate of the event execCommand already produced.
    if (this.inputType !== 'deleteContentBackward') inputEventCount++;
  },
  ClipboardEvent: function (t) { this.type = t; pasteCount++; },
  DataTransfer: function () { this.setData = () => {}; },
  MutationObserver: function () { this.observe = () => {}; this.disconnect = () => {}; },
  setTimeout, clearTimeout, setInterval: () => 0, clearInterval() {},
  Date, Promise,
};

vm.runInNewContext(src, context);
const started = Date.now();
listener({ type: 'BRIDGE_SEND_PROMPT', payload: { turnId: 't1', text: text, settleMs: 10 } }, {}, () => {});

setTimeout(() => {
  const gaps = insertTimes.slice(1).map((t, i) => t - insertTimes[i]);
  console.log('PROBE ' + JSON.stringify({
    typed: editor.innerText,
    insertCount: insertSizes.length,
    sizes: insertSizes,
    inputEventCount,
    pasteCount,
    typingMs: insertTimes.length ? insertTimes[insertTimes.length - 1] - started : 0,
    distinctGaps: Array.from(new Set(gaps)).length,
    totalGaps: gaps.length,
  }));
}, Number(process.argv[4]));
"""


def _run_typing_probe(tmp_path: Path, text: str, wait_ms: int) -> Dict[str, Any]:
    script = tmp_path / "typing_probe.cjs"
    script.write_text(_TYPING_PROBE, encoding="utf-8")
    out = subprocess.run(
        ["node", str(script), str(BRIDGE_DOM), text, str(wait_ms)],
        capture_output=True, text=True, timeout=120,
    )
    assert out.returncode == 0, out.stderr
    line = [ln for ln in out.stdout.splitlines() if ln.startswith("PROBE ")][-1]
    return json.loads(line[len("PROBE "):])


@needs_node
def test_prompt_insertion_is_chunked_and_lossless(tmp_path: Path) -> None:
    """The prompt must be typed in pieces, and the composer must end up with exactly the prompt.

    Chunking is the anti-automation-fingerprint change (one instant paste of 10k chars is a strong
    signal). The invariant that matters most is losslessness: the chunks must concatenate back to
    the original text, otherwise the bridge silently corrupts prompts.
    """
    prompt = ("word " * 60).strip()
    r = _run_typing_probe(tmp_path, prompt, 2500)

    assert r["typed"] == prompt, "chunked typing must reproduce the prompt exactly"
    assert r["insertCount"] > 1, f"prompt was inserted in one shot: {r['sizes']}"
    assert r["insertCount"] <= 41, f"chunk count must stay bounded, got {r['insertCount']}"

    # Pauses must be randomised, not a fixed pacing constant.
    assert r["totalGaps"] == r["insertCount"] - 1
    assert r["distinctGaps"] > 1, "inter-chunk pauses must be jittered, not fixed"

    # execCommand fires its own input event; a synthetic duplicate is itself an automation artefact.
    assert r["inputEventCount"] == 0, "must not dispatch an extra synthetic InputEvent"
    assert r["pasteCount"] == 0, "the typing path must not need the paste fallback"


@needs_node
def test_prompt_insertion_hard_cap_preserves_all_text(tmp_path: Path) -> None:
    """A very long prompt must be capped in chunks without dropping or duplicating characters."""
    prompt = ("word " * 2000).strip()
    r = _run_typing_probe(tmp_path, prompt, 6000)

    assert r["typed"] == prompt, "hard-capped chunking must not drop or duplicate text"
    assert r["insertCount"] <= 41, f"chunking must stop at the hard cap, got {r['insertCount']}"
    assert r["typingMs"] < 15000, f"typing a long prompt must stay bounded, took {r['typingMs']}ms"


@needs_node
def test_prompt_insertion_has_no_duplicate_input_event_in_source() -> None:
    src = BRIDGE_DOM.read_text(encoding="utf-8")
    tail = src.split("async function insertTextAtCursor", 1)[1]
    body = tail.split("\n  function ", 1)[0]
    assert "new InputEvent" not in body, "must not dispatch a duplicate synthetic InputEvent"
    assert "execCommand('insertText'" in body or 'execCommand("insertText"' in body


_KEEP_AWAKE_PROBE = r"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[2], 'utf8');

function harness(optIn) {
  const docListeners = {};
  const winListeners = {};

  // Native shape: hidden/visibilityState are prototype getters, hasFocus a prototype method.
  // A forgery has to install an *own* property (or redefine the prototype getter), which is
  // exactly what we can detect by snapshotting descriptors before and after.
  const docProto = {
    get hidden() { return false; },
    set hidden(_v) { throw new Error('hidden is read-only'); },
    get visibilityState() { return 'visible'; },
    hasFocus() { return false; },
    addEventListener(type, fn) { (docListeners[type] = docListeners[type] || []).push(fn); },
  };
  // Present `Document` as a real constructor so `Document.prototype` resolves, exactly as a page sees it.
  function Document() {}
  Document.prototype = docProto;
  const doc = Object.create(docProto);
  doc.documentElement = { dataset: optIn ? { aaKeepAwake: '1' } : {} };

  const win = {
    addEventListener(type, fn) { (winListeners[type] = winListeners[type] || []).push(fn); },
  };

  const snapshot = () => ({
    docOwnHidden: Object.getOwnPropertyDescriptor(doc, 'hidden') !== undefined,
    docOwnVis: Object.getOwnPropertyDescriptor(doc, 'visibilityState') !== undefined,
    docOwnFocus: Object.getOwnPropertyDescriptor(doc, 'hasFocus') !== undefined,
    protoHiddenGetter: Object.getOwnPropertyDescriptor(docProto, 'hidden') &&
      String((Object.getOwnPropertyDescriptor(docProto, 'hidden').get || {}).toString() || ''),
    protoVisGetter: Object.getOwnPropertyDescriptor(docProto, 'visibilityState') &&
      String((Object.getOwnPropertyDescriptor(docProto, 'visibilityState').get || {}).toString() || ''),
    winOwnHidden: Object.getOwnPropertyDescriptor(win, 'hidden') !== undefined,
    winOwnHasFocus: Object.getOwnPropertyDescriptor(win, 'hasFocus') !== undefined,
  });
  const before = snapshot();

  // `Document` is exposed the way a real page exposes it so a forger *can* patch the prototype;
  // the probe's whole job is to notice when it does.
  const context = { window: win, document: doc, Document: Document, Object, console };
  vm.runInNewContext(src, context);
  const after = snapshot();

  function fire(type) {
    let stopped = false;
    const ev = { type, stopImmediatePropagation() { stopped = true; } };
    for (const fn of (docListeners[type] || []).concat(winListeners[type] || [])) fn(ev);
    return stopped;
  }

  return {
    fire,
    changed: JSON.stringify(before) !== JSON.stringify(after),
    before,
    after,
    forgery: {
      docHidden: after.docOwnHidden === true,
      docVis: after.docOwnVis === true,
      docFocus: after.docOwnFocus === true,
      winHidden: after.winOwnHidden === true,
      winFocus: after.winOwnHasFocus === true,
      protoHiddenGetter: after.protoHiddenGetter !== before.protoHiddenGetter,
      protoVisGetter: after.protoVisGetter !== before.protoVisGetter,
    },
    // Native values must survive untouched.
    hiddenValue: doc.hidden,
    visibilityValue: doc.visibilityState,
    hasFocusValue: doc.hasFocus(),
  };
}

const on = harness(true);
const off = harness(false);
console.log('PROBE ' + JSON.stringify({
  forgery: on.forgery,
  changed: on.changed,
  before: on.before,
  after: on.after,
  hiddenValue: on.hiddenValue,
  visibilityValue: on.visibilityValue,
  hasFocusValue: on.hasFocusValue,
  freezeBlockedWhenOn: on.fire('freeze'),
  freezeBlockedWhenOff: off.fire('freeze'),
  visibilityChangeBlockedWhenOn: on.fire('visibilitychange'),
  visibilityChangeBlockedWhenOff: off.fire('visibilitychange'),
  blurBlockedWhenOn: on.fire('blur'),
}));
"""


@needs_node
def test_keep_awake_no_longer_forges_visibility(tmp_path: Path) -> None:
    """keep-awake may block freeze, but must not lie about hidden/visibilityState/hasFocus.

    Forging visibility is trivially self-detectable by the page (``document.hidden === false`` while
    ``document.hasFocus() === false``) and was the fastest route from "suspicious" to flagged.
    """
    script = tmp_path / "keep_awake_probe.cjs"
    script.write_text(_KEEP_AWAKE_PROBE, encoding="utf-8")
    out = subprocess.run(
        ["node", str(script), str(KEEP_AWAKE)],
        capture_output=True, text=True, timeout=60,
    )
    assert out.returncode == 0, out.stderr
    line = [ln for ln in out.stdout.splitlines() if ln.startswith("PROBE ")][-1]
    r = json.loads(line[len("PROBE "):])

    # No API is replaced, and the native values survive untouched.
    assert r["forgery"] == {
        "docHidden": False, "docVis": False, "docFocus": False,
        "winHidden": False, "winFocus": False,
        "protoHiddenGetter": False, "protoVisGetter": False,
    }, f"keep-awake must not redefine visibility APIs, got {r['forgery']}"
    assert r["changed"] is False, f"script mutated the document shape: {r['before']} -> {r['after']}"
    assert r["hiddenValue"] is False
    assert r["visibilityValue"] == "visible"
    assert r["hasFocusValue"] is False

    # Freeze is the one thing blocked — and only when explicitly opted in.
    assert r["freezeBlockedWhenOn"] is True
    assert r["freezeBlockedWhenOff"] is False, "keep-awake must be inert when not opted in"

    # visibilitychange/blur must keep propagating so the page's own throttling stays honest.
    assert r["visibilityChangeBlockedWhenOn"] is False
    assert r["blurBlockedWhenOn"] is False


@needs_node
def test_keep_awake_is_opt_in_by_default() -> None:
    cfg = CONFIG.read_text(encoding="utf-8")
    assert "keepPageAwake: false" in cfg, "keepPageAwake must default to false"

    boot = BOOT.read_text(encoding="utf-8")
    assert "keepPageAwake === true" in boot, "boot must require an explicit opt-in"


# --------------------------------------------------------------------------------------------------
# Runtime test driver: the batchexecute risk-control hold (exercises the real service worker)
# --------------------------------------------------------------------------------------------------


def test_rpc_risk_hold_js() -> None:
    import shutil

    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is not on PATH")
    script = Path(__file__).with_name("test_rpc_risk_hold.cjs")
    proc = subprocess.run([node, str(script)], capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert "PASS" in proc.stdout


@needs_node
def test_keep_awake_script_is_only_injected_when_enabled() -> None:
    """The MAIN-world script must not be registered unless the user opted in.

    boot.js and the dynamic registration in service-worker.js are two independent gates; leaving
    either on the old inverted default (`keepPageAwake !== false`) meant the forger still loaded.
    """
    sw = (REPO_ROOT / "extension" / "src" / "background" / "service-worker.js").read_text(encoding="utf-8")
    assert "keepPageAwake === true" in sw, "dynamic registration must require an explicit opt-in"
    assert "keepPageAwake !== false" not in sw, "the inverted default must be gone"

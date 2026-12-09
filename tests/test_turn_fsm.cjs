'use strict';

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

function loadModule(relPath, sandbox) {
  const full = path.join(__dirname, '..', relPath);
  const code = fs.readFileSync(full, 'utf8');
  vm.runInContext(code, sandbox, { filename: relPath });
}

const sandbox = vm.createContext({
  window: {},
  console: console,
  Date: Date,
  Math: Math,
  Set: Set,
  Map: Map,
  RegExp: RegExp,
  Array: Array,
  Object: Object,
  String: String,
  Number: Number,
  Boolean: Boolean,
});
sandbox.window = sandbox;
sandbox.self = sandbox;

loadModule('extension/src/content/dom-selectors.js', sandbox);
loadModule('extension/src/content/turn-fsm.js', sandbox);

// 1. Selector catalog sanity
assert.ok(sandbox.GWB_SELECTORS, 'GWB_SELECTORS should be registered');
assert.strictEqual(typeof sandbox.GWB_SELECTORS.editor, 'string');
assert.ok(sandbox.GWB_SELECTORS.editor.includes('contenteditable="true"'));
assert.strictEqual(typeof sandbox.GWB_SELECTORS.schemaVersion, 'string');

// 2. Turn FSM lifecycle: active network stream MUST block premature COMPLETED
const fsm = sandbox.GWB_TURN_FSM.createTurnFSM({ settleMs: 1200 });
assert.strictEqual(fsm.getState(), 'SUBMITTING');

// Network stream opens, text starts arriving
let st = fsm.step({
  now: 600,
  stopVisible: true,
  netActiveStreams: 1,
  hasText: true,
  hasResponseContent: true,
  idleMs: 0,
  elapsedMs: 600,
});
assert.strictEqual(st.state, 'STREAMING');
assert.strictEqual(st.canFinish, false);

// Simulate Stop button temporarily vanishing while network stream is STILL open!
st = fsm.step({
  now: 3500,
  stopVisible: false,
  netActiveStreams: 1,
  hasText: true,
  hasResponseContent: true,
  idleMs: 2500,
  elapsedMs: 3500,
});
assert.strictEqual(st.canFinish, false, 'Active network stream must prevent premature COMPLETED');
assert.strictEqual(st.state, 'STREAMING');

// Network stream closes and Stop button is gone -> enters SETTLING first (idle resets on busy->idle)
st = fsm.step({
  now: 4000,
  stopVisible: false,
  netActiveStreams: 0,
  hasText: true,
  hasResponseContent: true,
  idleMs: 2500,
  elapsedMs: 4000,
});
assert.strictEqual(st.canFinish, false);
assert.strictEqual(st.state, 'SETTLING');

// After settleMs with stable text and no active network streams -> COMPLETED
st = fsm.step({
  now: 5500,
  stopVisible: false,
  netActiveStreams: 0,
  hasText: true,
  hasResponseContent: true,
  idleMs: 1500,
  elapsedMs: 5500,
});
assert.strictEqual(st.canFinish, true);
fsm.markTerminal(fsm.STATES.COMPLETED);
assert.strictEqual(fsm.getState(), 'COMPLETED');

console.log('test_turn_fsm.cjs: ALL PASSED');

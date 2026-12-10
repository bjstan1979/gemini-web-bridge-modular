'use strict';
// Regression checks for the review fixes. No browser.
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const assert = require('node:assert');

const root = path.resolve(__dirname, '..');
const wsCode = fs.readFileSync(path.join(root, 'extension/src/background/bridge-ws.js'), 'utf8');
const netCode = fs.readFileSync(path.join(root, 'extension/src/content/net-observer.js'), 'utf8');
const rpcParser = require(path.join(root, 'extension/src/shared/rpc-parser.js'));

function makeContext(store, profileId) {
  const opened = [];
  class FakeWS {
    constructor(url) {
      this.url = url;
      this.readyState = 1;
      opened.push(url);
      FakeWS.last = this;
    }
    send() {}
    close() { this.readyState = 3; }
  }
  FakeWS.OPEN = 1;
  FakeWS.CONNECTING = 0;
  FakeWS.last = null;
  const sandbox = {
    console: { log() {}, warn() {}, error() {} },
    URL, URLSearchParams, WebSocket: FakeWS,
    setTimeout, clearTimeout, setInterval: () => 0, clearInterval() {},
    GWB_RPC_PARSER: rpcParser,
    fetch: async () => ({ ok: false, status: 404, url: '', text: async () => '' }),
    GEMINI_BRIDGE_BOOTSTRAP: {
      wsUrl: 'ws://127.0.0.1:9/ws/extension',
      httpUrl: 'http://127.0.0.1:9',
      token: 'tok',
      profileId,
    },
    chrome: {
      runtime: {
        onMessage: { addListener() {} }, onInstalled: { addListener() {} },
        onStartup: { addListener() {} }, onSuspend: { addListener() {} },
        getManifest: () => ({ version: '1' }), lastError: null,
      },
      alarms: { onAlarm: { addListener() {} }, create() {}, clear() {}, clearAll() {} },
      storage: {
        local: {
          get(_k, cb) {
            const v = { gwbBridgeSettings: store.local || null };
            if (cb) cb(v);
            return Promise.resolve(v);
          },
          set(v, cb) {
            if (v && v.gwbBridgeSettings) store.local = v.gwbBridgeSettings;
            if (cb) cb();
            return Promise.resolve();
          },
          remove(_k, cb) { if (cb) cb(); },
        },
        session: {
          get(keys) {
            const key = Array.isArray(keys) ? keys[0] : keys;
            return Promise.resolve({ [key]: store.session[key] });
          },
          set(obj) { Object.assign(store.session, obj); return Promise.resolve(); },
        },
        onChanged: { addListener() {} },
      },
      tabs: {
        onUpdated: { addListener() {}, removeListener() {} },
        onRemoved: { addListener() {} },
        query: async () => [],
        get(_id, cb) { if (cb) cb(null); },
        sendMessage() {},
      },
      scripting: { executeScript: async () => [] },
    },
  };
  sandbox.self = sandbox;
  sandbox.globalThis = sandbox;
  vm.runInNewContext(wsCode, sandbox, { filename: 'bridge-ws.js' });
  return { opened, FakeWS };
}

(async () => {
  const store = { session: {}, local: null };
  const first = makeContext(store, 'pro1');
  await new Promise((r) => setTimeout(r, 40));
  const before = first.opened.length;
  assert.ok(before >= 1, 'cold start should connect');
  first.FakeWS.last.onclose({ code: 4004, wasClean: true });
  await new Promise((r) => setTimeout(r, 30));
  assert.strictEqual(first.opened.length, before, 'same lifetime must not reconnect after 4004');
  assert.ok(store.session.gwbSingleAccountBlocked, 'block must survive in session storage');

  const second = makeContext(store, 'pro2');
  await new Promise((r) => setTimeout(r, 40));
  assert.strictEqual(second.opened.length, 0, 'restart must stay blocked even if bootstrap now says pro2');

  const events = [];
  const encoded = new TextEncoder().encode('partial');
  const fakeResp = {
    status: 429,
    ok: false,
    clone() {
      return {
        body: {
          getReader() {
            let sent = false;
            return {
              read: async () => (sent ? { done: true } : (sent = true, { done: false, value: encoded })),
            };
          },
        },
      };
    },
  };
  const netSandbox = {
    console, URL, TextDecoder,
    setTimeout: (fn) => setTimeout(fn, 0),
    location: { origin: 'https://gemini.google.com' },
    postMessage(msg) { events.push(msg); },
    fetch: async () => fakeResp,
  };
  netSandbox.window = netSandbox;
  netSandbox.self = netSandbox;
  vm.runInNewContext(netCode, netSandbox, { filename: 'net-observer.js' });
  await netSandbox.fetch('https://gemini.google.com/StreamGenerate?x=1', { method: 'POST' });
  await new Promise((r) => setTimeout(r, 40));
  const names = events.map((e) => (e && e.event) || '').filter(Boolean);
  assert.ok(names.includes('net_error'), '429 stream must be net_error, got ' + names.join(','));
  assert.ok(!names.includes('net_end'), '429 stream must not be a clean end');
  console.log('review-fixes.cjs ok');
})().catch((err) => {
  console.error(err);
  process.exit(1);
});

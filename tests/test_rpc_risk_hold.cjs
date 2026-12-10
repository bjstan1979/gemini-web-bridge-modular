'use strict';

// Regression test: batchexecute must not hammer Google after an auth/risk-control rejection.
//
// Before the fix, a 401/403/429 response triggered an *immediate* second attempt (the retry loop
// had no delay), which is exactly the pattern Google escalates from "soft limit" to a real block.
// Now: HTTP 400 still gets one delayed retry (stale SNlM0e), while 401/403/429 enter a
// risk-control hold and issue no further rpc calls at all.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const ROOT = path.join(__dirname, '..');
const rpcParser = require(path.join(ROOT, 'extension', 'src', 'shared', 'rpc-parser.js'));
const wsCode = fs.readFileSync(path.join(ROOT, 'extension', 'src', 'background', 'bridge-ws.js'), 'utf8');

function makeWrbFrame(rpcId, payloadObj) {
  const outer = [['wrb.fr', rpcId, JSON.stringify(payloadObj), null, null, null, 'generic']];
  const line = JSON.stringify(outer);
  return `${line.length}\n${line}\n`;
}

const listRaw = ")]}'\n\n" + makeWrbFrame('MaZiqc', [
  null, null, [['c_conv111111', 'Task One', [1730000000]]],
]);

class FakeWebSocket {
  constructor(url) {
    this.url = url;
    this.readyState = 1;
    FakeWebSocket.last = this;
    setTimeout(() => this.onopen && this.onopen(), 0);
  }
  send(raw) {
    try {
      const msg = JSON.parse(String(raw));
      if (msg && msg.type) FakeWebSocket.sent.push(msg);
    } catch (e) { /* ignore non-JSON frames */ }
  }
  close() {}
}
FakeWebSocket.sent = [];
FakeWebSocket.OPEN = 1;
FakeWebSocket.CONNECTING = 0;
FakeWebSocket.CLOSING = 2;
FakeWebSocket.CLOSED = 3;

async function runScenario(statusForFirstCall) {
  FakeWebSocket.sent = [];
FakeWebSocket.OPEN = 1;
FakeWebSocket.CONNECTING = 0;
FakeWebSocket.CLOSING = 2;
FakeWebSocket.CLOSED = 3;
  const sentMsgs = FakeWebSocket.sent;
  const rpcMetaCalls = { n: 0 };
  const fetchTimes = [];
  let rpcFetchCount = 0;

  const sandbox = {
    console,
    URL,
    URLSearchParams,
    WebSocket: FakeWebSocket,
    GWB_RPC_PARSER: rpcParser,
    fetch: async (url) => {
      const u = String(url);
      if (u.includes('rpcids=MaZiqc')) {
        rpcFetchCount++;
        fetchTimes.push(Date.now());
        if (rpcFetchCount === 1) {
          return { ok: false, status: statusForFirstCall, text: async () => '' };
        }
        return { ok: true, status: 200, text: async () => listRaw };
      }
      return { ok: false, status: 404, text: async () => '' };
    },
    setTimeout,
    clearTimeout,
    setInterval: () => 0,
    clearInterval: () => {},
    GEMINI_BRIDGE_BOOTSTRAP: { wsUrl: 'ws://127.0.0.1:18765/ws/extension', token: 'tok', profileId: 'default' },
    chrome: {
      runtime: {
        onMessage: { addListener: () => {} },
        onInstalled: { addListener: () => {} },
        onStartup: { addListener: () => {} },
        onSuspend: { addListener: () => {} },
        getManifest: () => ({ version: '1.0.0' }),
        lastError: null,
        getPlatformInfo: (cb) => cb && cb({ os: 'linux' }),
      },
      alarms: {
        onAlarm: { addListener: () => {} },
        create: () => {},
        clear: () => {},
        clearAll: () => {},
      },
      storage: {
        local: {
          get: (keys, cb) => { if (typeof keys === 'function') keys({}); else if (cb) cb({}); },
          set: (_v, cb) => { if (cb) cb(); },
          remove: (_k, cb) => { if (cb) cb(); },
        },
        onChanged: { addListener: () => {} },
      },
      tabs: {
        onUpdated: { addListener: () => {}, removeListener: () => {} },
        query: async () => [{ id: 10, active: true, status: 'complete', url: 'https://gemini.google.com/app/x' }],
        get: (id, cb) => cb({ id, active: true, status: 'complete', url: 'https://gemini.google.com/app/x' }),
        sendMessage: (tabId, msg, cb) => {
          if (msg.type === 'BRIDGE_GET_RPC_META') {
            rpcMetaCalls.n++;
            return cb({ ok: true, meta: { at: 'at_' + rpcMetaCalls.n, bl: 'bl', fSid: '1' } });
          }
          return cb({ ok: true, editorReady: true, url: 'https://gemini.google.com/app/x' });
        },
      },
      scripting: { executeScript: async () => [] },
    },
  };
  sandbox.self = sandbox;
  sandbox.globalThis = sandbox;

  vm.runInNewContext(wsCode, sandbox, { filename: 'bridge-ws.js' });
  await new Promise((r) => setTimeout(r, 30));

  const ws = FakeWebSocket.last;
  const reqIds = [];
  const send = (payload) => {
    reqIds.push(payload.requestId);
    ws.onmessage({ data: JSON.stringify(payload) });
  };

  send({ type: 'LIST_CONVERSATIONS', requestId: 'req_1' });
  // Wait long enough for a delayed retry to have happened if one was scheduled.
  const deadline = Date.now() + 2500;
  while (Date.now() < deadline) {
    await new Promise((r) => setTimeout(r, 20));
    if (sentMsgs.some((m) => m.requestId === 'req_1' && m.ok !== undefined)) break;
  }
  const firstResp = sentMsgs.find((m) => m.requestId === 'req_1' && m.ok !== undefined);

  // A second request after the hold must also be refused without touching the network.
  const countBefore = rpcFetchCount;
  send({ type: 'LIST_CONVERSATIONS', requestId: 'req_2' });
  await new Promise((r) => setTimeout(r, 400));
  const secondResp = sentMsgs.find((m) => m.requestId === 'req_2' && m.ok !== undefined);

  return { firstResp, secondResp, rpcFetchCount, countBefore, fetchTimes, allMsgs: sentMsgs };
}

async function main() {
  // --- HTTP 400: stale token, one *delayed* retry is expected ---
  {
    const r = await runScenario(400);
    // countBefore is sampled right after the first request settles, before req_2.
    assert.equal(r.countBefore, 2, 'HTTP 400 must retry exactly once (stale SNlM0e)');
    const gap = r.fetchTimes[1] - r.fetchTimes[0];
    assert.ok(gap >= 500, `retry must be delayed, observed gap ${gap}ms (was 0ms before the fix)`);
    assert.ok(r.firstResp && r.firstResp.ok, 'the delayed retry should succeed in this scenario');
  }

  // --- HTTP 401 / 403 / 429: risk control, no retry, and a hold that blocks later rpc calls ---
  for (const status of [401, 403, 429]) {
    const r = await runScenario(status);
    assert.equal(
      r.rpcFetchCount, 1,
      `HTTP ${status} must NOT be retried immediately (observed ${r.rpcFetchCount} rpc calls)`
    );
    assert.ok(r.firstResp, `HTTP ${status} must still answer the caller`);
    // The RPC result must not be reported: the handler falls back to the DOM content script.
    assert.equal(
      r.firstResp.source, 'dom',
      `HTTP ${status} must fall back to the DOM reader instead of serving an RPC result`
    );

    // Subsequent page-level RPCs must be suppressed while the hold is active.
    assert.equal(
      r.rpcFetchCount, r.countBefore,
      `a request issued during the risk-control hold must not reach the network (HTTP ${status})`
    );
    assert.ok(r.secondResp, 'the suppressed request must still get a response');
    assert.equal(r.secondResp.source, 'dom', 'the held request must also use the DOM fallback');
  }

  console.log('test_rpc_risk_hold: PASS');
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});

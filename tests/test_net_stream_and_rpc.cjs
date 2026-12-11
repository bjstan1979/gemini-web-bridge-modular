'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const ROOT = path.join(__dirname, '..');
const rpcParser = require(path.join(ROOT, 'extension', 'src', 'shared', 'rpc-parser.js'));

function makeWrbFrame(rpcId, payloadObj) {
  const outer = [['wrb.fr', rpcId, JSON.stringify(payloadObj), null, null, null, 'generic']];
  const line = JSON.stringify(outer);
  return `${line.length}\n${line}\n`;
}

async function testRpcParserStreamAndBatch() {
  // 1) Incremental StreamGenerate decoding with thinking trace + cumulative Markdown
  const decoder = rpcParser.createStreamFrameDecoder();
  const cand1 = ['rc_1', ['Hello **world**'], null, null, null, null, null, null, null, null,
    null, null, null, null, null, null, null, null, null, null,
    null, null, null, null, null, null, null, null, null, null,
    null, null, null, null, null, null, null, [['Step 1: inspect repo']]];
  const payload1 = [null, ['c_abc123456', 'r_1'], null, null, [cand1]];
  const cand2 = ['rc_1', ['Hello **world**\n\nDone!'], null, null, null, null, null, null, null, null,
    null, null, null, null, null, null, null, null, null, null,
    null, null, null, null, null, null, null, null, null, null,
    null, null, null, null, null, null, null, [['Step 1: inspect repo\nStep 2: verify']]];
  const payload2 = [null, ['c_abc123456', 'r_1'], null, null, [cand2]];

  const wire = ")]}'\n\n" + makeWrbFrame(null, payload1) + makeWrbFrame(null, payload2);
  // Split across arbitrary byte boundaries
  const f1 = decoder.push(wire.slice(0, 45), false);
  const f2 = decoder.push(wire.slice(45), true);
  const allFrames = f1.concat(f2);
  assert.equal(allFrames.length, 2, 'must decode both StreamGenerate frames');

  const snaps = allFrames
    .flatMap((fr) => rpcParser.extractWrbPayloads(fr))
    .map((w) => rpcParser.extractStreamTurnSnapshot(w.payload))
    .filter(Boolean);
  assert.equal(snaps.length, 2);
  assert.equal(snaps[0].conversationId, 'abc123456');
  assert.equal(snaps[0].text, 'Hello **world**');
  assert.equal(snaps[0].thought, 'Step 1: inspect repo');
  assert.equal(snaps[1].text, 'Hello **world**\n\nDone!');
  assert.equal(snaps[1].thought, 'Step 1: inspect repo\nStep 2: verify');

  // 2) MaZiqc conversations list
  const listRaw = ")]}'\n\n" + makeWrbFrame('MaZiqc', [
    null,
    null,
    [
      ['c_conv111111', 'Task Audit One', [1730000000]],
      ['c_conv222222', 'Task Audit Two', [1730000050]],
    ],
  ]);
  const items = rpcParser.parseBatchConversationsList(listRaw, 'conv222222');
  assert.equal(items.length, 2);
  assert.equal(items[0].id, 'conv111111');
  assert.equal(items[0].url, 'https://gemini.google.com/app/conv111111');
  assert.equal(items[0].active, false);
  assert.equal(items[1].id, 'conv222222');
  assert.equal(items[1].active, true);

  // 3) hNvQHb conversation turns (newest-first on wire -> chronological normalized)
  const turnsRaw = ")]}'\n\n" + makeWrbFrame('hNvQHb', [
    [
      // Newer turn first
      [
        ['c_conv222222', 'r_2'],
        null,
        [['Line 1 prompt\nLine 2 prompt']],
        [[['rc_2', ['Exact **final** markdown reply\n```js\nconsole.log(1)\n```']]]],
        [1730000200],
      ],
      // Older turn second
      [
        ['c_conv222222', 'r_1'],
        null,
        [['Earlier prompt']],
        [[['rc_1', ['Earlier reply']]]],
        [1730000100],
      ],
    ],
  ]);
  const parsedTurns = rpcParser.parseBatchConversationTurns(turnsRaw, 'c_conv222222');
  assert.ok(parsedTurns && parsedTurns.ok);
  assert.equal(parsedTurns.userTurnCount, 2);
  assert.equal(parsedTurns.responseCount, 2);
  assert.equal(parsedTurns.lastUserPrompt, 'Line 1 prompt\nLine 2 prompt');
  assert.equal(parsedTurns.lastReply, 'Exact **final** markdown reply\n```js\nconsole.log(1)\n```');

  // 4) HTML session meta extraction
  const meta = rpcParser.extractSessionMetaFromHtml('window.WIZ_global_data={"SNlM0e":"tok_abc:123","cfb2h":"boq_test","FdrFJe":"-999"};');
  assert.deepEqual(meta, { at: 'tok_abc:123', bl: 'boq_test', fSid: '-999' });
}

async function testTurnFsmFastNetSettleAndAlwaysAllowGuard() {
  const fsmCode = fs.readFileSync(path.join(ROOT, 'extension', 'src', 'content', 'turn-fsm.js'), 'utf8');
  const box = { globalThis: {} };
  box.globalThis = box;
  vm.runInNewContext(fsmCode, box);
  const { createTurnFSM } = box.GWB_TURN_FSM;

  // Clean network stream end finishes in 250ms instead of 1600ms
  const fsm1 = createTurnFSM({ settleMs: 1600 });
  fsm1.markActivity();
  const sFast = fsm1.step({
    now: 1000,
    stopVisible: false,
    activeCardsCount: 0,
    toolExecSpinning: false,
    spinning: false,
    hasToolCardInResp: false,
    toolCardCount: 0,
    netActiveStreams: 0,
    netStreamCleanEnd: true,
    hasText: true,
    hasResponseContent: true,
    idleMs: 260,
    elapsedMs: 1000,
  });
  assert.equal(sFast.canFinish, true, 'netStreamCleanEnd should settle in ~250ms instead of 1600ms');

  // Must NEVER finish while Always Allow confirmation card is still visible, even if netStreamCleanEnd is true
  const fsm2 = createTurnFSM({ settleMs: 1600 });
  fsm2.markActivity();
  const sBlocked = fsm2.step({
    now: 1000,
    stopVisible: false,
    activeCardsCount: 1,
    toolExecSpinning: false,
    spinning: false,
    hasToolCardInResp: true,
    toolCardCount: 1,
    netActiveStreams: 0,
    netStreamCleanEnd: true,
    hasText: true,
    hasResponseContent: true,
    idleMs: 5000,
    elapsedMs: 5000,
  });
  assert.equal(sBlocked.canFinish, false, 'confirmation card must block completion until Always Allow clicks it');

  // Active spinner after Stream 1 ends must still get spinner grace instead of finishing at 250ms
  const fsm3 = createTurnFSM({ settleMs: 1600 });
  fsm3.markActivity();
  const sSpinEarly = fsm3.step({
    now: 1000,
    stopVisible: false,
    activeCardsCount: 0,
    toolExecSpinning: false,
    spinning: true,
    hasToolCardInResp: false,
    toolCardCount: 0,
    netActiveStreams: 0,
    netStreamCleanEnd: true,
    hasText: true,
    hasResponseContent: true,
    idleMs: 260,
    elapsedMs: 1000,
  });
  assert.equal(sSpinEarly.canFinish, false, 'active spinner after clean stream end must not finish at 260ms');
  const sSpinGrace = fsm3.step({
    now: 2600,
    stopVisible: false,
    activeCardsCount: 0,
    toolExecSpinning: false,
    spinning: true,
    hasToolCardInResp: false,
    toolCardCount: 0,
    netActiveStreams: 0,
    netStreamCleanEnd: true,
    hasText: true,
    hasResponseContent: true,
    idleMs: 1600,
    elapsedMs: 2600,
  });
  assert.equal(sSpinGrace.canFinish, true, 'static spinner should still settle once netSpinnerGraceMs elapses');
}

async function testNetObserverParsesFetchStream() {
  const netCode = fs.readFileSync(path.join(ROOT, 'extension', 'src', 'content', 'net-observer.js'), 'utf8');
  const posted = [];
  const cand = ['rc_1', ['Streamed directly from network!'], null, null, null, null, null, null, null, null,
    null, null, null, null, null, null, null, null, null, null,
    null, null, null, null, null, null, null, null, null, null,
    null, null, null, null, null, null, null, [['Raw network thought']]];
  const wire = ")]}'\n\n" + makeWrbFrame(null, [null, ['c_netconv99', 'r_1'], null, null, [cand]]);
  const encoded = new TextEncoder().encode(wire);

  const fakeResp = {
    clone: () => ({
      body: {
        getReader: () => {
          let sent = false;
          return {
            read: async () => {
              if (!sent) {
                sent = true;
                return { done: false, value: encoded };
              }
              return { done: true, value: undefined };
            },
          };
        },
      },
    }),
  };

  const sandbox = {
    console,
    URL,
    TextDecoder,
    setTimeout: () => 0,
    location: { origin: 'https://gemini.google.com' },
    WIZ_global_data: { SNlM0e: 'at_wiz_1', cfb2h: 'bl_wiz_1', FdrFJe: '12345' },
    GWB_RPC_PARSER: rpcParser,
    addEventListener: () => {},
    postMessage: (msg) => posted.push(msg),
    fetch: async () => fakeResp,
  };
  sandbox.window = sandbox;
  sandbox.globalThis = sandbox;

  vm.runInNewContext(netCode, sandbox, { filename: 'net-observer.js' });
  await sandbox.fetch('https://gemini.google.com/_/BardChatUi/data/assistant.lamda.BardFrontendService/StreamGenerate?bl=bl_wiz_1', {
    method: 'POST',
    body: 'at=at_wiz_1',
  });
  await new Promise((r) => setTimeout(r, 40));

  const payloadEv = posted.find((m) => m.event === 'net_payload');
  const endEv = posted.find((m) => m.event === 'net_end' && m.isGenStream);
  assert.ok(payloadEv, 'net-observer must emit net_payload');
  assert.equal(payloadEv.text, 'Streamed directly from network!');
  assert.equal(payloadEv.thought, 'Raw network thought');
  assert.equal(payloadEv.conversationId, 'netconv99');
  assert.ok(endEv && endEv.hasParsedPayload === true);
  assert.equal(endEv.finalText, 'Streamed directly from network!');
}

async function testBridgeWsRpcHistoryDoesNotDisturbTaskTab() {
  const wsCode = fs.readFileSync(path.join(ROOT, 'extension', 'src', 'background', 'bridge-ws.js'), 'utf8');
  const sentMsgs = [];
  const activeIntervals = [];
  const activeTimeouts = [];
  let tabUpdateCalls = 0;
  let domListCalls = 0;
  let wsSock = null;

  function FakeWebSocket(url) {
    this.url = url;
    this.readyState = 1;
    this.send = (raw) => sentMsgs.push(JSON.parse(raw));
    this.close = () => { this.readyState = 3; };
    wsSock = this;
    const self = this;
    activeTimeouts.push(setTimeout(() => { if (self.onopen) self.onopen(); }, 5));
  }
  FakeWebSocket.CONNECTING = 0;
  FakeWebSocket.OPEN = 1;
  FakeWebSocket.CLOSED = 3;

  const listRaw = ")]}'\n\n" + makeWrbFrame('MaZiqc', [
    null, null, [['c_rpcchat1', 'RPC History Chat', [1730000000]]],
  ]);
  const turnsRaw = ")]}'\n\n" + makeWrbFrame('hNvQHb', [[
    [
      ['c_rpcchat1', 'r_1'],
      null,
      [['Prompt via RPC\nLine 2']],
      [[['rc_1', ['Exact RPC markdown reply']]]],
      [1730000100],
    ],
  ]]);

  const sandbox = {
    console,
    URL,
    URLSearchParams,
    WebSocket: FakeWebSocket,
    GWB_RPC_PARSER: rpcParser,
    fetch: async (url) => {
      if (String(url).includes('rpcids=MaZiqc')) {
        return { ok: true, status: 200, text: async () => listRaw };
      }
      if (String(url).includes('rpcids=hNvQHb')) {
        return { ok: true, status: 200, text: async () => turnsRaw };
      }
      return { ok: false, status: 404, text: async () => '' };
    },
    setTimeout: (fn, ms) => { const id = setTimeout(fn, ms); activeTimeouts.push(id); return id; },
    clearTimeout,
    setInterval: (fn, ms) => { const id = setInterval(fn, ms); activeIntervals.push(id); return id; },
    clearInterval,
    GEMINI_BRIDGE_BOOTSTRAP: { wsUrl: 'ws://127.0.0.1:18765/ws/extension', token: 'tok', profileId: 'default' },
    chrome: {
      storage: { local: { get: async () => ({}), set: async () => {} }, session: { get: async () => ({}), set: async () => {} } },
      alarms: { create: () => {}, onAlarm: { addListener: () => {} } },
      runtime: {
        lastError: null,
        getManifest: () => ({ version: '1.5.0' }),
        onMessage: { addListener: () => {} },
        onStartup: { addListener: () => {} },
        onInstalled: { addListener: () => {} },
      },
      tabs: {
        onUpdated: { addListener: () => {}, removeListener: () => {} },
        query: async () => [{ id: 10, active: true, status: 'complete', url: 'https://gemini.google.com/app/running_task_conv' }],
        update: async () => { tabUpdateCalls++; return { id: 10 }; },
        sendMessage: (tabId, msg, cb) => {
          if (msg.type === 'BRIDGE_GET_RPC_META') {
            return cb({ ok: true, meta: { at: 'at_tok_1', bl: 'bl_1', fSid: '999' } });
          }
          if (msg.type === 'BRIDGE_LIST_CONVERSATIONS') {
            domListCalls++;
            return cb({ ok: true, items: [] });
          }
          return cb({ ok: true, editorReady: true, url: 'https://gemini.google.com/app/running_task_conv', conversationId: 'running_task_conv', conversationTitle: 'Running Task', isNewChat: false });
        },
      },
      scripting: { executeScript: async () => [] },
    },
  };
  sandbox.self = sandbox;
  sandbox.globalThis = sandbox;

  try {
    vm.runInNewContext(wsCode, sandbox, { filename: 'bridge-ws.js' });
    await new Promise((r) => setTimeout(r, 40));

    // 1) /history via RPC
    wsSock.onmessage({ data: JSON.stringify({ type: 'LIST_CONVERSATIONS', requestId: 'req_list_rpc' }) });
    const d1 = Date.now() + 2000;
    while (Date.now() < d1 && !sentMsgs.some((m) => m.requestId === 'req_list_rpc')) {
      await new Promise((r) => setTimeout(r, 15));
    }
    const listResp = sentMsgs.find((m) => m.requestId === 'req_list_rpc');
    assert.ok(listResp && listResp.ok === true);
    assert.equal(listResp.source, 'rpc');
    assert.equal(listResp.items[0].id, 'rpcchat1');
    assert.equal(tabUpdateCalls, 0, 'LIST_CONVERSATIONS must not navigate the running Task tab');

    // 2) /history 1 with readOnly: true while a Task is running -> returns exact RPC history without tab navigation
    wsSock.onmessage({ data: JSON.stringify({ type: 'OPEN_CONVERSATION', target: '1', readOnly: true, requestId: 'req_open_rpc' }) });
    const d2 = Date.now() + 2000;
    while (Date.now() < d2 && !sentMsgs.some((m) => m.requestId === 'req_open_rpc')) {
      await new Promise((r) => setTimeout(r, 15));
    }
    const openResp = sentMsgs.find((m) => m.requestId === 'req_open_rpc');
    assert.ok(openResp && openResp.ok === true);
    assert.equal(openResp.source, 'rpc');
    assert.equal(openResp.lastUserPrompt, 'Prompt via RPC\nLine 2');
    assert.equal(openResp.lastReply, 'Exact RPC markdown reply');
    assert.equal(tabUpdateCalls, 0, 'readOnly RPC history must not navigate or interrupt running Task tab');
    const badHello = sentMsgs.find((m) => m.type === 'HELLO' && m.conversationId === 'rpcchat1');
    assert.equal(badHello, undefined, 'readOnly RPC history must not emit HELLO overwriting active Task tab');
  } finally {
    for (const id of activeIntervals) clearInterval(id);
    for (const id of activeTimeouts) clearTimeout(id);
    if (wsSock) wsSock.close();
  }
}

async function testBridgeWsAccountPrefix400RetryAndReadOnlyFallbackSafety() {
  const wsCode = fs.readFileSync(path.join(ROOT, 'extension', 'src', 'background', 'bridge-ws.js'), 'utf8');
  const sentMsgs = [];
  const activeIntervals = [];
  const activeTimeouts = [];
  const fetchedUrls = [];
  let metaCalls = 0;
  let activeTabUpdates = 0;
  let tempTabCreated = 0;
  let tempTabRemoved = 0;
  let updateCompletedBeforeOpenSent = false;
  let wsSock = null;

  function FakeWebSocket(url) {
    this.url = url;
    this.readyState = 1;
    this.send = (raw) => sentMsgs.push(JSON.parse(raw));
    this.close = () => { this.readyState = 3; };
    wsSock = this;
    const self = this;
    activeTimeouts.push(setTimeout(() => { if (self.onopen) self.onopen(); }, 5));
  }
  FakeWebSocket.CONNECTING = 0;
  FakeWebSocket.OPEN = 1;
  FakeWebSocket.CLOSED = 3;

  const listRaw = ")]}'\n\n" + makeWrbFrame('MaZiqc', [
    null, null, [['c_acct1chat', 'Account 1 Chat', [1730000000]]],
  ]);
  const turnsRaw = ")]}'\n\n" + makeWrbFrame('hNvQHb', [[
    [['c_acct1chat', 'r_1'], null, [['Acct 1 prompt']], [[['rc_1', ['Acct 1 reply']]]], [1730000100]],
  ]]);
  let listFetchCount = 0;
  let forceTurnsRpcFail = false;

  const sandbox = {
    console,
    URL,
    URLSearchParams,
    WebSocket: FakeWebSocket,
    GWB_RPC_PARSER: rpcParser,
    fetch: async (url) => {
      const u = String(url);
      fetchedUrls.push(u);
      if (u.includes('rpcids=MaZiqc')) {
        listFetchCount++;
        // First attempt returns HTTP 400 (stale SNlM0e); must invalidate cache and retry once!
        if (listFetchCount === 1) {
          return { ok: false, status: 400, text: async () => '' };
        }
        return { ok: true, status: 200, text: async () => listRaw };
      }
      if (u.includes('rpcids=hNvQHb')) {
        if (forceTurnsRpcFail) {
          return { ok: false, status: 500, text: async () => '' };
        }
        return { ok: true, status: 200, text: async () => turnsRaw };
      }
      return { ok: false, status: 404, text: async () => '' };
    },
    setTimeout: (fn, ms) => { const id = setTimeout(fn, ms); activeTimeouts.push(id); return id; },
    clearTimeout,
    setInterval: (fn, ms) => { const id = setInterval(fn, ms); activeIntervals.push(id); return id; },
    clearInterval,
    GEMINI_BRIDGE_BOOTSTRAP: { wsUrl: 'ws://127.0.0.1:18765/ws/extension', token: 'tok', profileId: 'default' },
    chrome: {
      storage: { local: { get: async () => ({}), set: async () => {} }, session: { get: async () => ({}), set: async () => {} } },
      alarms: { create: () => {}, onAlarm: { addListener: () => {} } },
      runtime: {
        lastError: null,
        getManifest: () => ({ version: '1.5.0' }),
        onMessage: { addListener: () => {} },
        onStartup: { addListener: () => {} },
        onInstalled: { addListener: () => {} },
      },
      tabs: {
        onUpdated: { addListener: () => {}, removeListener: () => {} },
        query: async () => [{ id: 10, active: true, status: 'complete', url: 'https://gemini.google.com/u/1/app/running_task' }],
        get: (id, cb) => cb({ id, active: id === 10, status: 'complete', url: 'https://gemini.google.com/u/1/app/acct1chat' }),
        create: async (opts) => { tempTabCreated++; return { id: 99, active: false, status: 'complete', url: opts.url }; },
        remove: async () => { tempTabRemoved++; },
        update: async () => {
          activeTabUpdates++;
          await new Promise((r) => setTimeout(r, 40));
          updateCompletedBeforeOpenSent = !sentMsgs.some((m) => m.requestId === 'req_open_switch');
          return { id: 10, status: 'complete', url: 'https://gemini.google.com/u/1/app/acct1chat' };
        },
        sendMessage: (tabId, msg, cb) => {
          if (msg.type === 'BRIDGE_GET_RPC_META') {
            metaCalls++;
            return cb({ ok: true, meta: { at: 'at_tok_' + metaCalls, bl: 'bl_1', fSid: '999' } });
          }
          if (msg.type === 'BRIDGE_CONVERSATION_PROGRESS') {
            return cb({
              ok: true,
              conversationId: 'acct1chat',
              url: 'https://gemini.google.com/u/1/app/acct1chat',
              title: 'Account 1 Chat',
              userTurnCount: 1,
              responseCount: 1,
              lastUserPrompt: 'Temp tab prompt',
              answerPreview: 'Temp tab reply',
              answerChars: 14,
              phase: 'completed',
            });
          }
          return cb({ ok: true, editorReady: true, url: 'https://gemini.google.com/u/1/app/running_task', conversationId: 'running_task', conversationTitle: 'Running', isNewChat: false });
        },
      },
      scripting: { executeScript: async () => [] },
    },
  };
  sandbox.self = sandbox;
  sandbox.globalThis = sandbox;

  try {
    vm.runInNewContext(wsCode, sandbox, { filename: 'bridge-ws.js' });
    await new Promise((r) => setTimeout(r, 40));

    // 1) /u/1/ account prefix routing + HTTP 400 cache invalidation & retry
    wsSock.onmessage({ data: JSON.stringify({ type: 'LIST_CONVERSATIONS', requestId: 'req_u1_list' }) });
    const d1 = Date.now() + 2000;
    while (Date.now() < d1 && !sentMsgs.some((m) => m.requestId === 'req_u1_list')) {
      await new Promise((r) => setTimeout(r, 15));
    }
    const listResp = sentMsgs.find((m) => m.requestId === 'req_u1_list');
    assert.ok(listResp && listResp.ok === true && listResp.source === 'rpc');
    assert.equal(listFetchCount, 2, 'HTTP 400 must invalidate cachedRpcMeta and retry once');
    assert.equal(metaCalls, 2, 'fresh RPC meta must be fetched after HTTP 400');
    assert.ok(fetchedUrls[0].startsWith('https://gemini.google.com/u/1/_/BardChatUi/data/batchexecute?'), 'must preserve /u/1/ account prefix');
    assert.equal(listResp.items[0].url, 'https://gemini.google.com/u/1/app/acct1chat');

    // 2) readOnly: true + RPC failure must NOT navigate active tab 10; must use isolated temp tab instead
    forceTurnsRpcFail = true;
    wsSock.onmessage({ data: JSON.stringify({ type: 'OPEN_CONVERSATION', target: '1', readOnly: true, requestId: 'req_ro_fallback' }) });
    const d2 = Date.now() + 3000;
    while (Date.now() < d2 && !sentMsgs.some((m) => m.requestId === 'req_ro_fallback')) {
      await new Promise((r) => setTimeout(r, 20));
    }
    const roFallback = sentMsgs.find((m) => m.requestId === 'req_ro_fallback');
    assert.ok(roFallback && roFallback.ok === true && roFallback.readOnly === true);
    assert.equal(activeTabUpdates, 0, 'readOnly fallback must never navigate the active Task tab');
    assert.equal(tempTabCreated, 1, 'readOnly fallback should inspect via an isolated inactive temp tab');
    assert.equal(tempTabRemoved, 1, 'isolated temp tab must be closed afterwards');
    assert.equal(roFallback.lastReply, 'Temp tab reply');

    // 3) Non-readOnly switch via RPC must await chrome.tabs.update before emitting CONVERSATION_OPENED
    forceTurnsRpcFail = false;
    wsSock.onmessage({ data: JSON.stringify({ type: 'OPEN_CONVERSATION', target: '1', readOnly: false, requestId: 'req_open_switch' }) });
    const d3 = Date.now() + 2000;
    while (Date.now() < d3 && !sentMsgs.some((m) => m.requestId === 'req_open_switch')) {
      await new Promise((r) => setTimeout(r, 15));
    }
    const swResp = sentMsgs.find((m) => m.requestId === 'req_open_switch');
    assert.ok(swResp && swResp.ok === true && swResp.source === 'rpc');
    assert.equal(activeTabUpdates, 1, 'non-readOnly switch must navigate active tab');
    assert.equal(updateCompletedBeforeOpenSent, true, 'tab navigation must be awaited before CONVERSATION_OPENED is sent');
  } finally {
    for (const id of activeIntervals) clearInterval(id);
    for (const id of activeTimeouts) clearTimeout(id);
    if (wsSock) wsSock.close();
  }
}

async function testBridgeWsIndependentSlotWindowIsolation() {
  const wsCode = fs.readFileSync(path.join(ROOT, 'extension', 'src', 'background', 'bridge-ws.js'), 'utf8');
  const sentMsgs = [];
  const activeIntervals = [];
  const activeTimeouts = [];
  const onMessageListeners = [];
  const promptRoutedTabs = [];
  const createdWindows = [];
  const removedWindows = [];
  let wsSock = null;

  function FakeWebSocket(url) {
    this.url = url;
    this.readyState = 1;
    this.send = (raw) => sentMsgs.push(JSON.parse(raw));
    this.close = () => { this.readyState = 3; };
    wsSock = this;
    const self = this;
    activeTimeouts.push(setTimeout(() => { if (self.onopen) self.onopen(); }, 5));
  }
  FakeWebSocket.CONNECTING = 0;
  FakeWebSocket.OPEN = 1;
  FakeWebSocket.CLOSED = 3;

  const tabsMap = new Map([
    [10, { id: 10, windowId: 1, active: true, status: 'complete', url: 'https://gemini.google.com/u/1/app/primary_conv' }],
  ]);

  const sandbox = {
    console,
    URL,
    URLSearchParams,
    WebSocket: FakeWebSocket,
    GWB_RPC_PARSER: rpcParser,
    setTimeout: (fn, ms) => { const id = setTimeout(fn, ms); activeTimeouts.push(id); return id; },
    clearTimeout,
    setInterval: (fn, ms) => { const id = setInterval(fn, ms); activeIntervals.push(id); return id; },
    clearInterval,
    GEMINI_BRIDGE_BOOTSTRAP: { wsUrl: 'ws://127.0.0.1:18765/ws/extension', token: 'tok', profileId: 'default' },
    chrome: {
      storage: { local: { get: async () => ({}), set: async () => {} }, session: { get: async () => ({}), set: async () => {} } },
      alarms: { create: () => {}, onAlarm: { addListener: () => {} } },
      runtime: {
        lastError: null,
        getManifest: () => ({ version: '1.5.0' }),
        onMessage: { addListener: (fn) => onMessageListeners.push(fn) },
        onStartup: { addListener: () => {} },
        onInstalled: { addListener: () => {} },
      },
      windows: {
        create: async (opts) => {
          createdWindows.push(opts);
          const tab = { id: 201, windowId: 51, active: true, status: 'complete', url: opts.url };
          tabsMap.set(tab.id, tab);
          return { id: 51, tabs: [tab] };
        },
        remove: async (winId) => {
          removedWindows.push(winId);
        },
      },
      tabs: {
        onUpdated: { addListener: () => {}, removeListener: () => {} },
        onRemoved: { addListener: () => {} },
        query: async () => Array.from(tabsMap.values()),
        get: (id, cb) => cb(tabsMap.get(id) || null),
        update: async (id, patch) => {
          const cur = tabsMap.get(id) || { id };
          Object.assign(cur, patch);
          tabsMap.set(id, cur);
          return cur;
        },
        sendMessage: (tabId, msg, cb) => {
          if (msg.type === 'BRIDGE_DOM_STATUS') {
            return cb({ ok: true, editorReady: true, url: (tabsMap.get(tabId) || {}).url || '', conversationId: tabId === 10 ? 'primary_conv' : '', conversationTitle: tabId === 10 ? 'Primary Chat' : 'New Chat', isNewChat: tabId !== 10 });
          }
          if (msg.type === 'BRIDGE_SEND_PROMPT') {
            promptRoutedTabs.push({ tabId, turnId: msg.payload.turnId });
            return cb({ ok: true });
          }
          if (msg.type === 'BRIDGE_CONVERSATION_PROGRESS') {
            return cb({
              ok: true,
              phase: tabId === 201 ? 'generating' : 'empty',
              isGenerating: tabId === 201,
              conversationId: tabId === 201 ? 'sec_conv' : 'primary_conv',
              url: (tabsMap.get(tabId) || {}).url || '',
            });
          }
          return cb({ ok: true });
        },
      },
      scripting: { executeScript: async () => [] },
    },
  };
  sandbox.self = sandbox;
  sandbox.globalThis = sandbox;

  try {
    vm.runInNewContext(wsCode, sandbox, { filename: 'bridge-ws.js' });
    await new Promise((r) => setTimeout(r, 40));

    // 1) Provision secondary slot_1 -> creates independent Chrome window with /u/1/app prefix
    wsSock.onmessage({ data: JSON.stringify({ type: 'ENSURE_SLOT_WINDOW', slotId: 'slot_1', requestId: 'req_slot_1' }) });
    const d1 = Date.now() + 2000;
    while (Date.now() < d1 && !sentMsgs.some((m) => m.requestId === 'req_slot_1')) {
      await new Promise((r) => setTimeout(r, 15));
    }
    const slotReady = sentMsgs.find((m) => m.requestId === 'req_slot_1');
    assert.ok(slotReady && slotReady.ok === true && slotReady.created === true);
    assert.equal(slotReady.tabId, 201);
    assert.equal(slotReady.windowId, 51);
    assert.equal(createdWindows[0].url, 'https://gemini.google.com/u/1/app');
    assert.equal(createdWindows[0].focused, false);

    // 1b) Restored secondary slot_2 with targetUrl opens directly at saved conversation URL
    const restoredUrl = 'https://gemini.google.com/u/1/app/saved_conv_999';
    wsSock.onmessage({
      data: JSON.stringify({
        type: 'ENSURE_SLOT_WINDOW',
        slotId: 'slot_2',
        targetUrl: restoredUrl,
        newChat: false,
        requestId: 'req_slot_2',
      }),
    });
    const d1b = Date.now() + 2000;
    while (Date.now() < d1b && !sentMsgs.some((m) => m.requestId === 'req_slot_2')) {
      await new Promise((r) => setTimeout(r, 15));
    }
    const slot2Ready = sentMsgs.find((m) => m.requestId === 'req_slot_2');
    assert.ok(slot2Ready && slot2Ready.ok === true && slot2Ready.created === true);
    assert.equal(createdWindows[1].url, restoredUrl);

    // 2) SEND_PROMPT with tabId=201 routes to slot_1; default SEND_PROMPT still routes to primary tab 10
    wsSock.onmessage({ data: JSON.stringify({ type: 'SEND_PROMPT', turnId: 'turn_sec', tabId: 201, slotId: 'slot_1', text: 'hi sec' }) });
    wsSock.onmessage({ data: JSON.stringify({ type: 'SEND_PROMPT', turnId: 'turn_pri', text: 'hi pri' }) });
    await new Promise((r) => setTimeout(r, 60));
    assert.ok(promptRoutedTabs.some((x) => x.turnId === 'turn_sec' && x.tabId === 201));
    assert.ok(promptRoutedTabs.some((x) => x.turnId === 'turn_pri' && x.tabId === 10));

    // 3) Secondary slot TURN_DONE forwards event over WS without overwriting primary HELLO metadata
    const listener = onMessageListeners[0];
    const helloCountBefore = sentMsgs.filter((m) => m.type === 'HELLO').length;
    listener(
      { type: 'BRIDGE_EVENT', event: { type: 'TAB_READY', conversationId: 'sec_conv', conversationTitle: 'Secondary Chat' } },
      { tab: { id: 201, url: 'https://gemini.google.com/u/1/app/sec_conv' } },
      () => {}
    );
    assert.equal(sentMsgs.filter((m) => m.type === 'HELLO').length, helloCountBefore, 'secondary TAB_READY must not emit primary HELLO');

    // 3b) INSPECT_CONVERSATION_PROGRESS with explicit tabId=201 inspects slot_1 tab, not primary tab 10
    wsSock.onmessage({
      data: JSON.stringify({
        type: 'INSPECT_CONVERSATION_PROGRESS',
        target: '',
        tabId: 201,
        slotId: 'slot_1',
        requestId: 'req_prog_slot1',
      }),
    });
    const d1c = Date.now() + 2000;
    while (Date.now() < d1c && !sentMsgs.some((m) => m.requestId === 'req_prog_slot1')) {
      await new Promise((r) => setTimeout(r, 15));
    }
    const progResp = sentMsgs.find((m) => m.requestId === 'req_prog_slot1');
    assert.ok(progResp && progResp.ok === true);
    assert.equal(progResp.source, 'slot_tab');
    assert.equal(progResp.tabId, 201);
    assert.equal(progResp.phase, 'generating');

    // 4) CLOSE_SLOT_WINDOW removes the dedicated Chrome window cleanly
    wsSock.onmessage({ data: JSON.stringify({ type: 'CLOSE_SLOT_WINDOW', slotId: 'slot_1', requestId: 'req_close_1' }) });
    const d2 = Date.now() + 2000;
    while (Date.now() < d2 && !sentMsgs.some((m) => m.requestId === 'req_close_1')) {
      await new Promise((r) => setTimeout(r, 15));
    }
    assert.deepEqual(removedWindows, [51]);
  } finally {
    for (const id of activeIntervals) clearInterval(id);
    for (const id of activeTimeouts) clearTimeout(id);
    if (wsSock) wsSock.close();
  }
}


async function testBridgeWsHistoryMergesDomTasksWithRpcChat() {
  const wsCode = fs.readFileSync(path.join(ROOT, 'extension', 'src', 'background', 'bridge-ws.js'), 'utf8');
  const sentMsgs = [];
  const activeIntervals = [];
  const activeTimeouts = [];
  let wsSock = null;

  function FakeWebSocket(url) {
    this.url = url;
    this.readyState = 1;
    this.send = (raw) => sentMsgs.push(JSON.parse(raw));
    this.close = () => { this.readyState = 3; };
    wsSock = this;
    const self = this;
    activeTimeouts.push(setTimeout(() => { if (self.onopen) self.onopen(); }, 5));
  }
  FakeWebSocket.CONNECTING = 0;
  FakeWebSocket.OPEN = 1;
  FakeWebSocket.CLOSED = 3;

  // MaZiqc RPC only returns standard Chat conversations and omits Task/Agent sessions
  const listRaw = ")]}'\n\n" + makeWrbFrame('MaZiqc', [
    null, null, [
      ['c_chat_shared', 'AI游戏开发引擎推荐', [1730000000]],
      ['c_chat_older', 'Older RPC-only Chat', [1729999000]],
    ],
  ]);

  const sandbox = {
    console,
    URL,
    URLSearchParams,
    WebSocket: FakeWebSocket,
    GWB_RPC_PARSER: rpcParser,
    fetch: async (url) => {
      if (String(url).includes('rpcids=MaZiqc')) {
        return { ok: true, status: 200, text: async () => listRaw };
      }
      return { ok: false, status: 404, text: async () => '' };
    },
    setTimeout: (fn, ms) => { const id = setTimeout(fn, ms); activeTimeouts.push(id); return id; },
    clearTimeout,
    setInterval: (fn, ms) => { const id = setInterval(fn, ms); activeIntervals.push(id); return id; },
    clearInterval,
    GEMINI_BRIDGE_BOOTSTRAP: { wsUrl: 'ws://127.0.0.1:18765/ws/extension', token: 'tok', profileId: 'default' },
    chrome: {
      storage: { local: { get: async () => ({}), set: async () => {} }, session: { get: async () => ({}), set: async () => {} } },
      alarms: { create: () => {}, onAlarm: { addListener: () => {} } },
      runtime: {
        lastError: null,
        getManifest: () => ({ version: '1.5.0' }),
        onMessage: { addListener: () => {} },
        onStartup: { addListener: () => {} },
        onInstalled: { addListener: () => {} },
      },
      tabs: {
        onUpdated: { addListener: () => {}, removeListener: () => {} },
        query: async () => [{ id: 10, active: true, status: 'complete', url: 'https://gemini.google.com/app/task_1' }],
        update: async () => ({ id: 10 }),
        sendMessage: (tabId, msg, cb) => {
          if (msg.type === 'BRIDGE_GET_RPC_META') {
            return cb({ ok: true, meta: { at: 'at_tok_1', bl: 'bl_1', fSid: '999' } });
          }
          if (msg.type === 'BRIDGE_LIST_CONVERSATIONS') {
            return cb({
              ok: true,
              items: [
                { id: 'task_1', title: 'Gemini Web Bridge 项目界面优化', url: 'https://gemini.google.com/app/task_1', current: true },
                { id: 'chat_shared', title: 'AI游戏开发引擎推荐', url: 'https://gemini.google.com/app/chat_shared', current: false },
                { id: 'task_2', title: 'GemBridge 本地部署需求分析', url: 'https://gemini.google.com/app/task_2', current: false },
              ],
            });
          }
          return cb({ ok: true, editorReady: true, url: 'https://gemini.google.com/app/task_1', conversationId: 'task_1', conversationTitle: 'Gemini Web Bridge 项目界面优化', isNewChat: false });
        },
      },
      scripting: { executeScript: async () => [] },
    },
  };
  sandbox.self = sandbox;
  sandbox.globalThis = sandbox;

  try {
    vm.runInNewContext(wsCode, sandbox, { filename: 'bridge-ws.js' });
    await new Promise((r) => setTimeout(r, 40));

    wsSock.onmessage({ data: JSON.stringify({ type: 'LIST_CONVERSATIONS', requestId: 'req_merge' }) });
    const d = Date.now() + 2000;
    while (Date.now() < d && !sentMsgs.some((m) => m.requestId === 'req_merge')) {
      await new Promise((r) => setTimeout(r, 15));
    }
    const resp = sentMsgs.find((m) => m.requestId === 'req_merge');
    assert.ok(resp && resp.ok === true);
    assert.equal(resp.source, 'dom+rpc');
    assert.deepEqual(
      resp.items.map((x) => x.id),
      ['task_1', 'chat_shared', 'task_2', 'chat_older'],
      'must preserve DOM Task+Chat order, dedupe shared chat, and append RPC-only chat'
    );
  } finally {
    for (const id of activeIntervals) clearInterval(id);
    for (const id of activeTimeouts) clearTimeout(id);
    if (wsSock) wsSock.close();
  }
}

(async () => {
  await testRpcParserStreamAndBatch();
  await testTurnFsmFastNetSettleAndAlwaysAllowGuard();
  await testNetObserverParsesFetchStream();
  await testBridgeWsRpcHistoryDoesNotDisturbTaskTab();
  await testBridgeWsHistoryMergesDomTasksWithRpcChat();
  await testBridgeWsAccountPrefix400RetryAndReadOnlyFallbackSafety();
  await testBridgeWsIndependentSlotWindowIsolation();
  console.log('test_net_stream_and_rpc.cjs: ALL PASSED');
})().catch((err) => {
  console.error(err);
  process.exit(1);
});

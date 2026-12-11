// Unit tests for off-screen browser window focus-rescue in extension/src/background/bridge-ws.js.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = path.join(__dirname, '..');
const bridgeWsSource = fs.readFileSync(
  path.join(root, 'extension', 'src', 'background', 'bridge-ws.js'),
  'utf8'
);

function loadBridgeWsContext({ windowsMap = {}, updateBehavior = null, baseTime = 1_700_000_000_000, sessionStore = null } = {}) {
  const sessionMem = sessionStore || {};
  let now = baseTime;
  const focusListeners = [];
  const removeWinListeners = [];
  const updates = [];

  class FakeDate extends Date {
    constructor(...args) {
      if (args.length === 0) super(now);
      else super(...args);
    }
    static now() {
      return now;
    }
  }

  const chrome = {
    runtime: {
      onStartup: { addListener() {} },
      onInstalled: { addListener() {} },
      onMessage: { addListener() {} },
      getManifest: () => ({ version: '1.4.1' }),
    },
    alarms: {
      create() {},
      onAlarm: { addListener() {} },
    },
    storage: {
      local: {
        get: async () => ({}),
        set: async () => {},
        remove: async () => {},
      },
      session: {
        get: async (key) => {
          if (typeof key === 'string') return key in sessionMem ? { [key]: sessionMem[key] } : {};
          return { ...sessionMem };
        },
        set: async (obj) => {
          Object.assign(sessionMem, obj || {});
        },
      },
    },
    tabs: {
      query: async () => [],
      onActivated: { addListener() {} },
      onUpdated: { addListener() {} },
      onRemoved: { addListener() {} },
    },
    windows: {
      WINDOW_ID_NONE: -1,
      get: async (id) => {
        if (!(id in windowsMap)) throw new Error('No window with id: ' + id);
        return windowsMap[id];
      },
      update: async (id, info) => {
        updates.push({ id, info });
        if (typeof updateBehavior === 'function') {
          return await updateBehavior(id, info);
        }
        if (windowsMap[id]) {
          Object.assign(windowsMap[id], info);
        }
        return windowsMap[id];
      },
      onFocusChanged: {
        addListener(fn) {
          focusListeners.push(fn);
        },
      },
      onRemoved: {
        addListener(fn) {
          removeWinListeners.push(fn);
        },
      },
    },
  };

  const ctx = {
    console,
    URL,
    Object,
    String,
    Number,
    Boolean,
    Array,
    Map,
    Set,
    Math,
    JSON,
    Promise,
    Error,
    RegExp,
    Date: FakeDate,
    setTimeout() {
      return 1;
    },
    clearTimeout() {},
    setInterval() {
      return 1;
    },
    clearInterval() {},
    chrome,
    WebSocket: function () {
      throw new Error('offline in unit test');
    },
  };
  ctx.self = ctx;
  ctx.globalThis = ctx;

  vm.runInNewContext(bridgeWsSource, ctx, { filename: 'bridge-ws.js' });

  return {
    api: ctx.GeminiBridgeWS,
    updates,
    focusListeners,
    removeWinListeners,
    setNow(t) {
      now = t;
    },
  };
}

async function runTests() {
  // 1. Off-screen bounds classification (including multi-monitor safety & boundary values)
  {
    const { api } = loadBridgeWsContext();
    assert.equal(api.isWindowBoundsOffScreen({ left: -2400, top: -2400 }), true);
    assert.equal(api.isWindowBoundsOffScreen({ left: -32000, top: -32000 }), true);
    assert.equal(api.isWindowBoundsOffScreen({ left: -32000, top: 0 }), true);
    assert.equal(api.isWindowBoundsOffScreen({ left: 0, top: -10000 }), true);
    assert.equal(api.isWindowBoundsOffScreen({ left: -2000, top: -2000 }), true);
    // Multi-monitor left secondary screens must NOT be misclassified as off-screen
    assert.equal(api.isWindowBoundsOffScreen({ left: -1920, top: 0 }), false);
    assert.equal(api.isWindowBoundsOffScreen({ left: -3840, top: 100 }), false);
    assert.equal(api.isWindowBoundsOffScreen({ left: -2400, top: 50 }), false);
    // Normal primary monitor coordinates
    assert.equal(api.isWindowBoundsOffScreen({ left: 120, top: 60 }), false);
    // Null / malformed inputs
    assert.equal(api.isWindowBoundsOffScreen(null), false);
    assert.equal(api.isWindowBoundsOffScreen({}), false);
    assert.equal(api.isWindowBoundsOffScreen({ left: NaN, top: -2400 }), false);
  }

  // 2. Startup grace window prevents flashing during silent Launch-All boot
  {
    const base = 1_700_000_000_000;
    const { api, updates } = loadBridgeWsContext({
      baseTime: base,
      windowsMap: {
        10: { id: 10, type: 'normal', left: -2400, top: -2400, width: 1280, height: 900 },
      },
    });
    const resEarly = await api.rescueOffScreenFocusedWindow(10, base + 2000);
    assert.equal(resEarly.rescued, false);
    assert.equal(resEarly.reason, 'startup_grace');
    assert.equal(updates.length, 0);

    // After grace window (>= 5000ms), focusing pulls the window onto the monitor
    const resAfter = await api.rescueOffScreenFocusedWindow(10, base + 6000);
    assert.equal(resAfter.rescued, true);
    assert.equal(updates.length, 1);
    assert.deepEqual(JSON.parse(JSON.stringify(updates[0])), {
      id: 10,
      info: { state: 'normal', left: 120, top: 60, focused: true },
    });
  }

  // 3. Corrupt tiny window size at -32000,-32000 restores sane dimensions
  {
    const base = 1_700_000_000_000;
    const { api, updates } = loadBridgeWsContext({
      baseTime: base,
      windowsMap: {
        22: { id: 22, type: 'normal', left: -32000, top: -32000, width: 160, height: 28 },
      },
    });
    const res = await api.rescueOffScreenFocusedWindow(22, base + 10_000);
    assert.equal(res.rescued, true);
    assert.deepEqual(JSON.parse(JSON.stringify(updates[0].info)), {
      state: 'normal',
      left: 120,
      top: 60,
      focused: true,
      width: 1280,
      height: 900,
    });
  }

  // 4. Concurrency + cooldown guard prevents update storms
  {
    const base = 1_700_000_000_000;
    let releaseUpdate;
    const gate = new Promise((resolve) => {
      releaseUpdate = resolve;
    });
    const { api, updates } = loadBridgeWsContext({
      baseTime: base,
      windowsMap: {
        33: { id: 33, type: 'normal', left: -2400, top: -2400, width: 1280, height: 900 },
      },
      updateBehavior: async () => {
        await gate;
      },
    });
    const p1 = api.rescueOffScreenFocusedWindow(33, base + 10_000);
    const p2 = api.rescueOffScreenFocusedWindow(33, base + 10_000);
    const r2 = await p2;
    assert.equal(r2.rescued, false);
    assert.equal(r2.reason, 'in_flight');
    releaseUpdate();
    const r1 = await p1;
    assert.equal(r1.rescued, true);
    assert.equal(updates.length, 1);

    // Immediate second call within 1500ms cooldown is skipped
    const r3 = await api.rescueOffScreenFocusedWindow(33, base + 10_500);
    assert.equal(r3.rescued, false);
    assert.equal(r3.reason, 'cooldown');
  }

  // 5. Non-normal window, invalid ID, and update API failure degrade gracefully
  {
    const base = 1_700_000_000_000;
    const { api, updates } = loadBridgeWsContext({
      baseTime: base,
      windowsMap: {
        44: { id: 44, type: 'popup', left: -2400, top: -2400, width: 460, height: 760 },
        55: { id: 55, type: 'normal', left: -2400, top: -2400, width: 1280, height: 900 },
      },
      updateBehavior: async () => {
        throw new Error('window closed mid-update');
      },
    });
    assert.equal((await api.rescueOffScreenFocusedWindow(-1, base + 10_000)).reason, 'invalid_window_id');
    assert.equal((await api.rescueOffScreenFocusedWindow(null, base + 10_000)).reason, 'invalid_window_id');
    assert.equal((await api.rescueOffScreenFocusedWindow(44, base + 10_000)).reason, 'non_normal_window');
    const errRes = await api.rescueOffScreenFocusedWindow(55, base + 10_000);
    assert.equal(errRes.rescued, false);
    assert.equal(errRes.reason, 'error');
    assert.equal(updates.length, 1);
  }

  // 6. Registered chrome.windows.onFocusChanged listener triggers rescue end-to-end
  {
    const base = 1_700_000_000_000;
    const ctx = loadBridgeWsContext({
      baseTime: base,
      windowsMap: {
        77: { id: 77, type: 'normal', left: -2400, top: -2400, width: 1280, height: 900 },
      },
    });
    assert.equal(ctx.focusListeners.length, 1);
    ctx.setNow(base + 8000);
    ctx.focusListeners[0](77);
    await new Promise((r) => setImmediate(r));
    assert.equal(ctx.updates.length, 1);
    assert.equal(ctx.updates[0].id, 77);
    assert.equal(ctx.updates[0].info.left, 120);
    assert.equal(ctx.updates[0].info.top, 60);
  }

  // 7. MV3 service worker wake-up reuses chrome.storage.session boot timestamp (no false startup_grace)
  {
    const browserBoot = 1_700_000_000_000;
    const sharedSession = {};
    // Initial worker boots and seeds session storage
    loadBridgeWsContext({ baseTime: browserBoot, sessionStore: sharedSession });
    await new Promise((r) => setImmediate(r));
    assert.equal(sharedSession.gwbFocusRescueBootMs, browserBoot);

    // 60 seconds later, MV3 cold-starts a brand-new worker on taskbar click
    const wakeTime = browserBoot + 60_000;
    const woken = loadBridgeWsContext({
      baseTime: wakeTime,
      sessionStore: sharedSession,
      windowsMap: {
        88: { id: 88, type: 'normal', left: -2400, top: -2400, width: 1280, height: 900 },
      },
    });
    const res = await woken.api.rescueOffScreenFocusedWindow(88, wakeTime + 10);
    assert.equal(res.rescued, true);
    assert.equal(woken.updates.length, 1);
    assert.equal(woken.updates[0].info.left, 120);
    assert.equal(woken.updates[0].info.top, 60);
  }

  // 8. Transient chrome.windows.update error does not lock out immediate retry via cooldown
  {
    const base = 1_700_000_000_000;
    let calls = 0;
    const { api, updates } = loadBridgeWsContext({
      baseTime: base,
      windowsMap: {
        99: { id: 99, type: 'normal', left: -2400, top: -2400, width: 1280, height: 900 },
      },
      updateBehavior: async () => {
        calls += 1;
        if (calls === 1) throw new Error('transient error');
      },
    });
    const rFail = await api.rescueOffScreenFocusedWindow(99, base + 10_000);
    assert.equal(rFail.rescued, false);
    assert.equal(rFail.reason, 'error');
    const rRetry = await api.rescueOffScreenFocusedWindow(99, base + 10_100);
    assert.equal(rRetry.rescued, true);
    assert.equal(updates.length, 2);
  }

  console.log('all window rescue checks passed');
}

runTests().catch((err) => {
  console.error(err);
  process.exit(1);
});

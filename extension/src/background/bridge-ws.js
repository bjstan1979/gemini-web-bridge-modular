/*
 * Gemini Web Local Bridge —— MV3 Service Worker WebSocket Client
 * -----------------------------------------------------------------
 * Runs inside the MV3 Service Worker (exempt from gemini.google.com page CSP).
 * Maintains a persistent WebSocket to ws://127.0.0.1:18765/ws/extension with
 * 20-second PING/PONG heartbeat + alarm watchdog + exponential backoff reconnect.
 * Routes bridge commands to the active gemini.google.com tab and fetches cross-origin
 * generated images (googleusercontent.com) with credentials.
 */
(function (root) {
  'use strict';

  const STORAGE_KEY = 'gemini_bridge_settings';
  const CONVERSATIONS_CACHE_KEY = 'gwb_last_conversations';
  const SLOT_TABS_CACHE_KEY = 'gwb_slot_tabs';
  const KEEPALIVE_ALARM = 'gwb-ws-keepalive';
  const HEARTBEAT_MS = 20000;
  const HEARTBEAT_TIMEOUT_MS = 45000;
  const CONNECT_TIMEOUT_MS = 10000;
  const MAX_PENDING_EVENTS = 150;
  const MIN_BACKOFF_MS = 1000;
  const MAX_BACKOFF_MS = 10000;
  // Short backoff before the single stale-token retry. 401/403/429 are risk-control signals and
  // no longer retry at all (see enterRiskControlHold), so this delay only covers the 400 case,
  // where the RPC token was stale and re-reading it once is legitimate.
  const RPC_RETRY_BACKOFF_MS = 600;
  // How long to stop issuing page-level RPCs after Google signals risk control (401/403/429).
  // Kept in memory only: a service-worker restart clearing it is acceptable, and it means the
  // hold cannot silently persist forever after the user has resolved the challenge by hand.
  const RISK_CONTROL_HOLD_MS = 10 * 60 * 1000;
  let riskControlHoldUntil = 0;

  function enterRiskControlHold(reason) {
    riskControlHoldUntil = Date.now() + RISK_CONTROL_HOLD_MS;
    console.warn('[GeminiBridgeWS] Risk-control hold for ' + Math.round(RISK_CONTROL_HOLD_MS / 1000) + 's: ' + reason);
    try {
      wsSend({
        type: 'QUOTA_NOTICE',
        message: 'Google 风控/限流信号（' + reason + '），已暂停网页端 RPC 请求 10 分钟。请人工确认账号状态。'
      });
    } catch (e) { /* ignore */ }
  }
  const MANIFEST_VERSION = (
    typeof chrome !== 'undefined' &&
    chrome.runtime &&
    typeof chrome.runtime.getManifest === 'function' &&
    chrome.runtime.getManifest().version
  ) || '1.4.0';
  const EXT_VERSION = MANIFEST_VERSION + '-bridge';

  let ws = null;
  let wsConnected = false;
  let connecting = false;
  let backoffMs = MIN_BACKOFF_MS;
  let reconnectTimer = 0;
  // Set when the bridge told us this window is not the active account (see sock.onclose below).
  let singleAccountBlocked = '';
  const SINGLE_ACCOUNT_BLOCK_KEY = 'gwbSingleAccountBlocked';
  let heartbeatTimer = 0;
  let connectWatchdog = 0;
  let lastPongAt = 0;
  const pendingTurnEvents = [];
  const TURN_EVENT_TYPES = {
    TURN_DONE: true,
    TURN_ERROR: true,
    OUTPUT_IMAGES: true,
    OUTPUT_FILES: true,
    STREAM_DELTA: true,
    THOUGHT_DELTA: true,
    TURN_STAGE: true
  };
  let clientId = 'ext_' + Math.random().toString(36).slice(2, 10);
  let lastTabInfo = {
    tabId: null,
    url: '',
    activeModel: '',
    thinkingLevel: '',
    availableModels: [],
    availableThinkingLevels: [],
    chatMode: 'Chat',
    conversationId: '',
    conversationTitle: 'New Chat',
    isNewChat: true
  };
  let urlSyncTimer = 0;
  const tempInspectTabIds = new Set();
  // Independent background window pool for concurrent named sessions (1 window = 1 active tab).
  const slotTabs = new Map(); // slotId -> { windowId, tabId }
  const slotTabIds = new Set();
  const slotEnsureLocks = new Map(); // slotId -> in-flight ensureSlotWindow promise

  function persistSlotTabs() {
    try {
      if (chrome && chrome.storage && chrome.storage.session && typeof chrome.storage.session.set === 'function') {
        const entries = [];
        slotTabs.forEach(function (value, key) { entries.push([key, value]); });
        chrome.storage.session.set({ [SLOT_TABS_CACHE_KEY]: entries });
      }
    } catch (e) { /* session storage is best effort */ }
  }

  function restoreSlotTabs() {
    return new Promise(function (resolve) {
      let settled = false;
      function finish(res) {
        if (settled) return;
        settled = true;
        try {
          const entries = res && res[SLOT_TABS_CACHE_KEY];
          if (Array.isArray(entries)) {
            entries.forEach(function (entry) {
              if (!Array.isArray(entry) || !entry[0] || !entry[1] || !entry[1].tabId) return;
              const key = String(entry[0]);
              if (!slotTabs.has(key)) {
                slotTabs.set(key, entry[1]);
                slotTabIds.add(Number(entry[1].tabId));
              }
            });
          }
        } catch (e) { /* ignore */ }
        resolve();
      }
      try {
        if (!chrome || !chrome.storage || !chrome.storage.session || typeof chrome.storage.session.get !== 'function') {
          finish(null);
          return;
        }
        const maybePromise = chrome.storage.session.get([SLOT_TABS_CACHE_KEY], finish);
        if (maybePromise && typeof maybePromise.then === 'function') {
          maybePromise.then(finish, function () { finish(null); });
        }
      } catch (e) {
        finish(null);
      }
    });
  }
  const slotTabsReady = restoreSlotTabs();

  function unregisterSlotTab(tabId) {
    if (!tabId) return;
    slotTabIds.delete(tabId);
    for (const entry of slotTabs.entries()) {
      if (entry[1] && entry[1].tabId === tabId) {
        slotTabs.delete(entry[0]);
      }
    }
    persistSlotTabs();
  }

  async function getTabByIdSafe(tabId) {
    if (!tabId) return null;
    try {
      // Native tabs.get rejects stale IDs, which must be treated as missing.
      return await new Promise(function (resolve) {
        chrome.tabs.get(tabId, function (t) {
          if (chrome.runtime && chrome.runtime.lastError) return resolve(null);
          resolve(t || null);
        });
      });
    } catch (e) {
      return null;
    }
  }

  async function waitForEditorReadyInTab(tabId, timeoutMs) {
    const deadline = Date.now() + (timeoutMs || 15000);
    while (Date.now() < deadline) {
      const cur = await getTabByIdSafe(tabId);
      if (!cur) return null;
      try {
        const st = await ensureContentScriptAndSend(cur, { type: 'BRIDGE_DOM_STATUS' });
        if (st && st.editorReady) return cur;
      } catch (e) { /* wait for page hydration */ }
      await new Promise(function (r) { setTimeout(r, 350); });
    }
    return await getTabByIdSafe(tabId);
  }

  async function ensureSlotWindow(msg) {
    const slotId = String((msg && msg.slotId) || '').trim();
    if (!slotId || slotId === 'slot_0') {
      const primary = await findGeminiTab(true);
      return {
        ok: !!(primary && primary.id),
        slotId: 'slot_0',
        windowId: (primary && primary.windowId) || null,
        tabId: (primary && primary.id) || null,
        created: false,
        url: (primary && primary.url) || ''
      };
    }
    // Serialize concurrent commands for the same slot so two callers cannot
    // both create a dedicated window before the first registration lands.
    const pending = slotEnsureLocks.get(slotId);
    if (pending) return await pending;
    const work = ensureSlotWindowUnlocked(msg, slotId);
    slotEnsureLocks.set(slotId, work);
    try {
      return await work;
    } finally {
      if (slotEnsureLocks.get(slotId) === work) slotEnsureLocks.delete(slotId);
    }
  }

  async function ensureSlotWindowUnlocked(msg, slotId) {
    const primaryTab = await findGeminiTab(false);
    const accountPrefix = resolveTabAccountPrefix(primaryTab);
    const freshAppUrl = 'https://gemini.google.com' + accountPrefix + '/app';
    const rawTargetUrl = (msg && typeof msg.targetUrl === 'string') ? msg.targetUrl.trim() : '';
    const initialUrl = (!msg || !msg.newChat) && rawTargetUrl.startsWith('https://gemini.google.com/')
      ? rawTargetUrl
      : freshAppUrl;

    const existing = slotTabs.get(slotId);
    if (existing && existing.tabId) {
      const liveTab = await getTabByIdSafe(existing.tabId);
      if (liveTab && liveTab.id) {
        if (msg && msg.newChat) {
          try {
            await chrome.tabs.update(liveTab.id, { url: freshAppUrl });
            await waitForTabComplete(liveTab.id, 18000);
            await waitForEditorReadyInTab(liveTab.id, 12000);
          } catch (e) { /* best effort */ }
        } else if (rawTargetUrl.startsWith('https://gemini.google.com/')) {
          const targetCid = extractConvIdFromUrl(rawTargetUrl);
          const currentCid = extractConvIdFromUrl(liveTab.url || '');
          if (targetCid ? (currentCid !== targetCid) : (liveTab.url !== rawTargetUrl)) {
            try {
              await chrome.tabs.update(liveTab.id, { url: rawTargetUrl });
              await waitForTabComplete(liveTab.id, 18000, targetCid);
              await waitForEditorReadyInTab(liveTab.id, 12000);
            } catch (e) { /* best effort */ }
          }
        }
        const refreshed = (await getTabByIdSafe(liveTab.id)) || liveTab;
        return {
          ok: true,
          slotId: slotId,
          windowId: refreshed.windowId || existing.windowId || null,
          tabId: refreshed.id,
          created: false,
          url: refreshed.url || freshAppUrl
        };
      }
      unregisterSlotTab(existing.tabId);
    }

    if (!chrome.windows || typeof chrome.windows.create !== 'function') {
      return { ok: false, slotId: slotId, error: 'chrome.windows.create API is unavailable.' };
    }

    let win = null;
    try {
      win = await chrome.windows.create({
        url: initialUrl,
        type: 'normal',
        focused: false,
        width: 1280,
        height: 900,
        left: -2400,
        top: -2400
      });
    } catch (e) {
      // Some Chrome versions reject negative coordinates on create; retry without coords (Win32 hides it right after).
      win = await chrome.windows.create({
        url: initialUrl,
        type: 'normal',
        focused: false,
        width: 1280,
        height: 900
      });
    }
    const createdTab = (win && Array.isArray(win.tabs) && win.tabs[0]) ? win.tabs[0] : null;
    if (!win || !createdTab || !createdTab.id) {
      return { ok: false, slotId: slotId, error: 'Failed to create dedicated Chrome window for slot ' + slotId };
    }

    slotTabs.set(slotId, { windowId: win.id, tabId: createdTab.id });
    slotTabIds.add(createdTab.id);
    persistSlotTabs();
    await waitForTabComplete(createdTab.id, 20000);
    const readyTab = (await waitForEditorReadyInTab(createdTab.id, 15000)) || createdTab;
    return {
      ok: true,
      slotId: slotId,
      windowId: win.id,
      tabId: createdTab.id,
      created: true,
      url: (readyTab && readyTab.url) || initialUrl
    };
  }

  async function closeSlotWindow(msg) {
    const slotId = String((msg && msg.slotId) || '').trim();
    const entry = slotId ? slotTabs.get(slotId) : null;
    const targetWinId = (entry && entry.windowId) || (msg && msg.windowId) || null;
    const targetTabId = (entry && entry.tabId) || (msg && msg.tabId) || null;
    if (slotId) slotTabs.delete(slotId);
    if (targetTabId) slotTabIds.delete(targetTabId);
    persistSlotTabs();
    try {
      if (targetWinId && chrome.windows && typeof chrome.windows.remove === 'function') {
        await chrome.windows.remove(targetWinId);
      } else if (targetTabId && chrome.tabs && typeof chrome.tabs.remove === 'function') {
        await chrome.tabs.remove(targetTabId);
      }
    } catch (e) { /* already closed */ }
    return { ok: true, slotId: slotId };
  }

  async function resolveCommandTab(msg, openIfMissing) {
    if (msg && msg.tabId) {
      const explicit = await getTabByIdSafe(Number(msg.tabId));
      if (explicit && explicit.id) return explicit;
    }
    if (msg && msg.slotId && msg.slotId !== 'slot_0') {
      const entry = slotTabs.get(String(msg.slotId));
      if (entry && entry.tabId) {
        const slotTab = await getTabByIdSafe(entry.tabId);
        if (slotTab && slotTab.id) return slotTab;
      }
      return null;
    }
    return await findGeminiTab(openIfMissing);
  }

  function isGenericConvTitle(title) {
    const t = String(title || '').trim();
    return !t || /^(?:New Chat|Untitled(?: Chat)?|新对话|发起新对话|Chat [a-zA-Z0-9_-]{6,8})$/i.test(t);
  }

  function log() {
    const args = Array.prototype.slice.call(arguments);
    args.unshift('[GeminiBridgeWS]');
    console.log.apply(console, args);
  }

  function warn() {
    const args = Array.prototype.slice.call(arguments);
    args.unshift('[GeminiBridgeWS]');
    console.warn.apply(console, args);
  }

  async function loadBridgeSettings() {
    const boot = root.GEMINI_BRIDGE_BOOTSTRAP || {};
    let stored = {};
    try {
      const res = await chrome.storage.local.get([STORAGE_KEY]);
      stored = (res && res[STORAGE_KEY]) || {};
    } catch (e) { /* ignore */ }

    // Bootstrap written by Start-Engine.ps1 takes precedence if token is non-empty
    const wsUrl = boot.wsUrl || stored.wsUrl || 'ws://127.0.0.1:18765/ws/extension';
    const httpUrl = boot.httpUrl || stored.httpUrl || 'http://127.0.0.1:18765';
    const token = boot.token || stored.token || '';
    const profileId = boot.profileId || stored.profileId || 'default';
    // Do not clear the block because the shared bootstrap file changed. A stale window's
    // service worker restarts and would otherwise adopt the new account's identity.

    if (boot.token && (stored.token !== boot.token || stored.profileId !== profileId || stored.wsUrl !== wsUrl)) {
      try {
        await chrome.storage.local.set({
          [STORAGE_KEY]: { wsUrl, httpUrl, token, profileId }
        });
      } catch (e) { /* ignore */ }
    }

    return { wsUrl, httpUrl, token, profileId };
  }

  async function getAAStats() {
    try {
      if (root.AAConfig && typeof root.AAConfig.loadStats === 'function') {
        const stats = await root.AAConfig.loadStats();
        const today = root.AAConfig.localDayKey();
        if (stats.day !== today) {
          return { totalClicks: stats.totalClicks || 0, todayClicks: 0, day: today, lastAt: stats.lastAt || 0 };
        }
        return stats;
      }
    } catch (e) { /* ignore */ }
    return { totalClicks: 0, todayClicks: 0, day: '', lastAt: 0 };
  }

  function isGeminiAppUrl(url) {
    return typeof url === 'string' && /^https:\/\/([^/]+\.)?gemini\.google(\.com)?\//i.test(url);
  }

  async function findGeminiTab(openIfMissing) {
    try {
      const tabs = await chrome.tabs.query({
        url: ['https://gemini.google.com/*', 'https://*.gemini.google.com/*']
      });
      // Usage/settings pages can be open too, but only /app tabs have a composer.
      const appTabs = (tabs || []).filter(function (t) {
        return !tempInspectTabIds.has(t.id) && !slotTabIds.has(t.id) && /^https:\/\/([^/]+\.)?gemini\.google\.com(?:\/u\/\d+)?\/app(?:[/?#]|$)/i.test(t.url || '');
      });
      if (appTabs.length) {
        // Prefer active tab in current window, then any active tab, then /app tab, then most recently accessed
        const sorted = appTabs.slice().sort(function (a, b) {
          const score = function (t) {
            let s = 0;
            if (t.active) s += 100;
            if (t.url && t.url.indexOf('/app') !== -1) s += 50;
            if (t.url && t.url.indexOf('/customize') === -1 && t.url.indexOf('/settings') === -1) s += 20;
            if (t.id === lastTabInfo.tabId) s += 10;
            return s;
          };
          return score(b) - score(a);
        });
        return sorted[0];
      }
      if (openIfMissing) {
        const created = await chrome.tabs.create({ url: 'https://gemini.google.com/app', active: true });
        await waitForTabComplete(created.id, 15000);
        return created;
      }
    } catch (e) {
      warn('findGeminiTab failed', e);
    }
    return null;
  }

  function waitForTabComplete(tabId, timeoutMs, expectedConvId) {
    return new Promise(function (resolve) {
      let done = false;
      const urlMatchesExpected = function (u) {
        if (!expectedConvId) return true;
        return extractConvIdFromUrl(u || '') === expectedConvId;
      };
      const timer = setTimeout(function () {
        if (done) return;
        done = true;
        chrome.tabs.onUpdated.removeListener(onUpdated);
        resolve(false);
      }, timeoutMs || 15000);

      function onUpdated(id, info, tab) {
        if (id === tabId && info.status === 'complete' && urlMatchesExpected((tab && tab.url) || info.url || '')) {
          if (done) return;
          done = true;
          clearTimeout(timer);
          chrome.tabs.onUpdated.removeListener(onUpdated);
          setTimeout(function () { resolve(true); }, 600);
        }
      }
      chrome.tabs.onUpdated.addListener(onUpdated);
      chrome.tabs.get(tabId, function (tab) {
        if (!chrome.runtime.lastError && tab && tab.status === 'complete' && urlMatchesExpected(tab.url || '') && !done) {
          done = true;
          clearTimeout(timer);
          chrome.tabs.onUpdated.removeListener(onUpdated);
          resolve(true);
        }
      });
    });
  }

  function sendTabMessage(tabId, payload) {
    return new Promise(function (resolve, reject) {
      chrome.tabs.sendMessage(tabId, payload, function (resp) {
        if (chrome.runtime.lastError) {
          reject(new Error(chrome.runtime.lastError.message || 'tabs.sendMessage failed'));
          return;
        }
        resolve(resp);
      });
    });
  }

  async function ensureContentScriptAndSend(tab, payload) {
    try {
      return await sendTabMessage(tab.id, payload);
    } catch (err) {
      // Content script might not have been injected yet (e.g. tab was open before extension reload)
      try {
        await chrome.scripting.executeScript({
          target: { tabId: tab.id },
          files: [
            'src/shared/config.js',
            'src/content/core.js',
            'src/content/engine.js',
            'src/content/boot.js',
            'src/content/dom-selectors.js',
            'src/content/turn-fsm.js',
            'src/content/bridge-dom.js'
          ]
        });
        await new Promise(function (r) { setTimeout(r, 400); });
        return await sendTabMessage(tab.id, payload);
      } catch (e2) {
        throw err;
      }
    }
  }

  function wsSend(obj) {
    if (!ws || ws.readyState !== WebSocket.OPEN) return false;
    try {
      ws.send(JSON.stringify(obj));
      return true;
    } catch (e) {
      warn('wsSend error', e);
      return false;
    }
  }

  async function sendHello(extra) {
    const cfg = await loadBridgeSettings();
    const aaStats = await getAAStats();
    const tab = await findGeminiTab(false);
    let tabStatus = null;
    if (tab && tab.id) {
      const prevConvId = extractConvIdFromUrl(lastTabInfo.url || '') || lastTabInfo.conversationId || '';
      const nextTabUrl = tab.url || lastTabInfo.url || '';
      const nextUrlConvId = extractConvIdFromUrl(nextTabUrl);
      if (nextUrlConvId !== prevConvId) {
        lastTabInfo.conversationId = nextUrlConvId;
        lastTabInfo.conversationTitle = '';
        lastTabInfo.isNewChat = !nextUrlConvId && /^https:\/\/gemini\.google\.com(?:\/u\/\d+)?\/app\/?(?:[?#]|$)/i.test(nextTabUrl);
      }
      lastTabInfo.tabId = tab.id;
      lastTabInfo.url = nextTabUrl;
      try {
        tabStatus = await ensureContentScriptAndSend(tab, { type: 'BRIDGE_DOM_STATUS' });
        if (tabStatus && tabStatus.ok) {
          if (tabStatus.activeModel) lastTabInfo.activeModel = tabStatus.activeModel;
          if (tabStatus.thinkingLevel !== undefined) lastTabInfo.thinkingLevel = tabStatus.thinkingLevel;
          if (tabStatus.chatMode) lastTabInfo.chatMode = tabStatus.chatMode;
          if (Array.isArray(tabStatus.availableModels) && tabStatus.availableModels.length) {
            lastTabInfo.availableModels = tabStatus.availableModels;
          }
          if (tabStatus.url) lastTabInfo.url = tabStatus.url;
          const domConvId = tabStatus.conversationId !== undefined
            ? String(tabStatus.conversationId || '')
            : extractConvIdFromUrl(lastTabInfo.url || '');
          const prevKnownId = lastTabInfo.conversationId || '';
          if (domConvId !== prevKnownId) {
            lastTabInfo.conversationTitle = '';
          }
          lastTabInfo.conversationId = domConvId;
          lastTabInfo.isNewChat = Boolean(tabStatus.isNewChat);
          const domTitle = String(tabStatus.conversationTitle || '').trim();
          if (lastTabInfo.isNewChat) {
            lastTabInfo.conversationTitle = 'New Chat';
          } else if (domTitle && (!lastTabInfo.conversationTitle || isGenericConvTitle(lastTabInfo.conversationTitle) || !isGenericConvTitle(domTitle))) {
            lastTabInfo.conversationTitle = domTitle;
          }
        }
      } catch (e) { /* tab may still be loading */ }
    }

    const fallbackUrl = (tabStatus && tabStatus.url) || (tab && tab.url) || lastTabInfo.url || '';
    const fallbackConvId = lastTabInfo.conversationId || extractConvIdFromUrl(fallbackUrl);
    const fallbackIsNew = lastTabInfo.isNewChat && !fallbackConvId;

    wsSend(Object.assign({
      type: 'HELLO',
      version: EXT_VERSION,
      clientId: clientId,
      profileId: cfg.profileId,
      tabId: tab ? tab.id : null,
      url: fallbackUrl,
      activeModel: lastTabInfo.activeModel || '',
      thinkingLevel: lastTabInfo.thinkingLevel || '',
      availableModels: lastTabInfo.availableModels || [],
      availableThinkingLevels: lastTabInfo.availableThinkingLevels || [],
      chatMode: lastTabInfo.chatMode || '',
      userTurns: (tabStatus && typeof tabStatus.userTurns === 'number') ? tabStatus.userTurns : 0,
      conversationId: fallbackConvId,
      conversationTitle: lastTabInfo.conversationTitle || (fallbackIsNew ? 'New Chat' : (fallbackConvId ? ('Chat ' + fallbackConvId.slice(0, 8)) : '')),
      isNewChat: fallbackIsNew,
      aaStats: aaStats,
      editorReady: !!(tabStatus && tabStatus.editorReady)
    }, extra || {}));
  }

  const MAX_GENERATED_FILE_BYTES = 50 * 1024 * 1024;
  const MEDIA_FETCH_TIMEOUT_MS = 60000;
  const MEDIA_UPLOAD_TIMEOUT_MS = 30000;
  const tabCaptureQueues = new Map();

  function buildLocalFileUrl(filename) {
    const normalized = String(filename || '').replace(/\\/g, '/');
    const drive = normalized.match(/^([A-Za-z]:)(\/.*)?$/);
    if (drive) return 'file:///' + drive[1] + String(drive[2] || '').split('/').map(encodeURIComponent).join('/');
    return 'file://' + normalized.split('/').map(encodeURIComponent).join('/');
  }

  function fetchWithTimeout(url, options, timeoutMs, kindLabel) {
    if (typeof AbortController === 'undefined') return fetch(url, options);
    const controller = new AbortController();
    const timer = setTimeout(function () { controller.abort(); }, timeoutMs);
    const init = Object.assign({}, options || {}, { signal: controller.signal });
    return fetch(url, init).catch(function (err) {
      if (controller.signal.aborted) throw new Error(kindLabel + ' request timed out');
      throw err;
    }).finally(function () { clearTimeout(timer); });
  }

  function isAllowedGeneratedFileUrl(rawUrl) {
    try {
      const u = new URL(rawUrl);
      if (u.protocol === 'data:') return true;
      const target = (u.protocol === 'blob:' && u.origin && u.origin !== 'null') ? new URL(u.origin) : u;
      if (target.protocol !== 'https:') return false;
      const host = (target.hostname || '').toLowerCase();
      return (
        host === 'gemini.google.com' ||
        host.endsWith('.gemini.google.com') ||
        host === 'googleusercontent.com' ||
        host.endsWith('.googleusercontent.com') ||
        host.endsWith('.usercontent.google.com') ||
        host.endsWith('.gstatic.com') ||
        host.endsWith('.googleapis.com') ||
        host.endsWith('.gvt1.com')
      );
    } catch (e) {
      return false;
    }
  }

  function arrayBufferToBase64(buf) {
    const bytes = new Uint8Array(buf);
    let binary = '';
    const chunkSize = 0x8000;
    for (let i = 0; i < bytes.length; i += chunkSize) {
      binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunkSize));
    }
    return btoa(binary);
  }

  async function fetchAllowedMediaBuffer(url, kindLabel) {
    if (!isAllowedGeneratedFileUrl(url)) {
      throw new Error('Blocked untrusted ' + kindLabel + ' URL origin');
    }
    const resp = await fetchWithTimeout(url, { credentials: 'include' }, MEDIA_FETCH_TIMEOUT_MS, kindLabel);
    if (!resp.ok) {
      throw new Error('HTTP ' + resp.status);
    }
    const lenHdr = Number(resp.headers.get('content-length') || 0);
    if (lenHdr > MAX_GENERATED_FILE_BYTES) {
      throw new Error(kindLabel + ' exceeds 50MB limit (' + Math.round(lenHdr / 1048576) + ' MB)');
    }
    const buf = await resp.arrayBuffer();
    if (buf.byteLength > MAX_GENERATED_FILE_BYTES) {
      throw new Error(kindLabel + ' exceeds 50MB limit (' + Math.round(buf.byteLength / 1048576) + ' MB)');
    }
    return { resp: resp, buf: buf };
  }

  async function fetchImageAsBase64(url) {
    const res = await fetchAllowedMediaBuffer(url, 'Image');
    const contentType = res.resp.headers.get('content-type') || 'image/png';
    return {
      mimeType: contentType.split(';')[0].trim(),
      dataBase64: arrayBufferToBase64(res.buf),
      sizeBytes: res.buf.byteLength
    };
  }

  function parseFilenameFromContentDisposition(cd) {
    if (!cd) return '';
    const extMatch = cd.match(/filename\*\s*=\s*(?:UTF-8''|utf-8'')([^;\r\n]+)/i);
    if (extMatch && extMatch[1]) {
      try {
        return decodeURIComponent(extMatch[1].trim().replace(/^["']|["']$/g, ''));
      } catch (e) { /* fall through */ }
    }
    const qMatch = cd.match(/filename\s*=\s*"([^"\r\n]+)"/i) || cd.match(/filename\s*=\s*([^;\r\n]+)/i);
    if (qMatch && qMatch[1]) {
      return qMatch[1].trim().replace(/^["']|["']$/g, '');
    }
    return '';
  }

  function parseFilenameFromUrl(rawUrl) {
    try {
      const u = new URL(rawUrl);
      const qn = u.searchParams.get('filename') || u.searchParams.get('name');
      if (qn) return qn;
      const seg = u.pathname.split('/').filter(Boolean).pop() || '';
      if (seg && /\.[a-z][a-z0-9]{0,7}$/i.test(seg)) return decodeURIComponent(seg);
    } catch (e) { /* ignore */ }
    return '';
  }

  async function uploadBinaryToBridge(buf, filename, mimeType, source) {
    try {
      const cfg = await loadBridgeSettings();
      const base = String(cfg.httpUrl || 'http://127.0.0.1:18765').replace(/\/+$/, '');
      const qs = new URLSearchParams({
        filename: String(filename || 'gemini_file'),
        source: String(source || 'generated')
      });
      const headers = {
        'Content-Type': String(mimeType || 'application/octet-stream')
      };
      if (cfg.token) {
        headers['x-goog-api-key'] = cfg.token;
      }
      const resp = await fetchWithTimeout(base + '/api/media/stream?' + qs.toString(), {
        method: 'POST',
        headers: headers,
        body: buf
      }, MEDIA_UPLOAD_TIMEOUT_MS, 'Media upload');
      if (!resp.ok) return null;
      const data = await resp.json();
      if (data && data.ok && data.record) {
        return data.record;
      }
    } catch (e) {
      warn('Binary HTTP stream upload failed, falling back to WS base64:', String(e && e.message || e));
    }
    return null;
  }

  async function fetchGeneratedFileAsBase64(url, fallbackName) {
    const res = await fetchAllowedMediaBuffer(url, 'File');
    const resp = res.resp;
    const buf = res.buf;
    const cd = resp.headers.get('content-disposition') || '';
    const ct = (resp.headers.get('content-type') || 'application/octet-stream').split(';')[0].trim();
    const filename = parseFilenameFromContentDisposition(cd)
      || fallbackName
      || parseFilenameFromUrl(resp.url || url)
      || 'gemini_file';

    // Data plane separation: stream raw binary directly over HTTP to /api/media/stream
    // so large files never bloat the WebSocket control plane with base64 JSON.
    const streamedRecord = await uploadBinaryToBridge(buf, filename, ct, 'generated');
    if (streamedRecord) {
      return {
        filename: streamedRecord.filename || filename,
        mimeType: streamedRecord.mime_type || streamedRecord.mime || ct,
        sizeBytes: Number(streamedRecord.size_bytes || streamedRecord.size || buf.byteLength),
        sourceUrl: url,
        alreadySaved: true,
        mediaRecord: streamedRecord
      };
    }

    return {
      filename: filename,
      mimeType: ct,
      dataBase64: arrayBufferToBase64(buf),
      sizeBytes: buf.byteLength,
      sourceUrl: url
    };
  }

  function captureGeneratedFilesInTab(tabId, targets) {
    const prev = tabCaptureQueues.get(tabId) || Promise.resolve();
    const run = prev.catch(function () {}).then(function () {
      return _captureGeneratedFilesInTabUnlocked(tabId, targets);
    });
    const cleanup = run.then(function () {}, function () {}).then(function () {
      if (tabCaptureQueues.get(tabId) === cleanup) {
        tabCaptureQueues.delete(tabId);
      }
    });
    tabCaptureQueues.set(tabId, cleanup);
    return run;
  }

  /**
   * Snapshot existing download ids, then wait for a download that is not in
   * that snapshot. Needed because chrome.downloads is only visible to the
   * service worker, while the export click happens in the page.
   */
  async function snapshotDownloadIds() {
    try {
      const items = await chrome.downloads.search({ limit: 200, orderBy: ['-startTime'] });
      return new Set((items || []).map(function (d) { return d.id; }));
    } catch (e) {
      return new Set();
    }
  }

  /**
   * Only downloads originating from Gemini may be attributed to a Canvas
   * export. Without this, any unrelated download started by the user inside
   * the wait window (or a stale entry from another origin) would be read and
   * shipped back as if Gemini produced it.
   */
  function isTrustedGeminiHostUrl(raw) {
    if (!raw) return false;
    try {
      const s = String(raw).trim();
      const target = s.indexOf('blob:') === 0 ? s.slice(5) : s;
      const u = new URL(target);
      if (u.protocol !== 'https:') return false;
      const host = (u.hostname || '').toLowerCase();
      return host === 'gemini.google.com'
        || host === 'googleusercontent.com'
        || host.endsWith('.googleusercontent.com')
        || host === 'usercontent.google.com'
        || host.endsWith('.usercontent.google.com');
    } catch (e) {
      return false;
    }
  }

  function isGeminiOriginatedDownload(item) {
    if (!item) return false;
    const rawUrl = String(item.url || '');
    const rawFinal = String(item.finalUrl || '');
    const rawRef = String(item.referrer || '');
    if (!rawUrl && !rawFinal && !rawRef) return false;
    // blob:/data: downloads originated in the Gemini tab (referrer host proves it).
    if (/^(blob:|data:)/i.test(rawUrl) && isTrustedGeminiHostUrl(rawRef)) {
      return true;
    }
    return isTrustedGeminiHostUrl(rawUrl)
      || isTrustedGeminiHostUrl(rawFinal)
      || isTrustedGeminiHostUrl(rawRef);
  }

  async function waitForNewDownload(baseline, timeoutMs) {
    const deadline = Date.now() + timeoutMs;
    const rejected = [];
    while (Date.now() < deadline) {
      let items = [];
      try {
        items = await chrome.downloads.search({ limit: 100, orderBy: ['-startTime'] });
      } catch (e) {
        items = [];
      }
      for (const d of items || []) {
        if (baseline && baseline.has(d.id)) continue;
        if (isGeminiOriginatedDownload(d)) return d;
        if (rejected.indexOf(d.id) === -1) rejected.push(d.id);
      }
      await new Promise(function (r) { setTimeout(r, 400); });
    }
    if (rejected.length) {
      const err = new Error('a download appeared but was not from Gemini');
      err.code = 'foreign_download';
      throw err;
    }
    return null;
  }

  /**
   * Canvas exports land in Chrome's download manager. Wait for the item to
   * finish, then read the file bytes via chrome.downloads + fetch(file://)
   * (the only path available once the page hands off to the downloader).
   */
  async function readChromeDownloadAsBase64(item, fallbackName) {
    const id = item && item.id;
    if (id === undefined || id === null) throw new Error('missing download id');
    let file = item;
    // Poll chrome.downloads.search until the download leaves "in_progress".
    const deadline = Date.now() + 30000;
    while (Date.now() < deadline) {
      let hits = [];
      try {
        hits = await chrome.downloads.search({ id: id });
      } catch (e) {
        throw new Error('downloads.search failed: ' + String(e && e.message || e));
      }
      if (hits && hits.length) {
        file = hits[0];
        if (file.state === 'complete') break;
        if (file.state === 'interrupted') {
          throw new Error('download interrupted: ' + String(file.error || 'unknown'));
        }
      }
      await new Promise(function (r) { setTimeout(r, 400); });
    }
    if (!file || file.state !== 'complete' || !file.filename) {
      throw new Error('download did not complete');
    }
    if (Number(file.fileSize || file.bytesReceived || 0) > MAX_GENERATED_FILE_BYTES) {
      throw new Error('File exceeds 50MB limit');
    }
    const url = buildLocalFileUrl(file.filename);
    const resp = await fetchWithTimeout(url, undefined, MEDIA_FETCH_TIMEOUT_MS, 'Local file read');
    if (!resp.ok) throw new Error('cannot read downloaded file: HTTP ' + resp.status);
    const buf = await resp.arrayBuffer();
    if (buf.byteLength > MAX_GENERATED_FILE_BYTES) throw new Error('File exceeds 50MB limit');
    const bytes = new Uint8Array(buf);
    let bin = '';
    const chunk = 0x8000;
    for (let i = 0; i < bytes.length; i += chunk) {
      bin += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
    }
    const base = String(file.filename).split(/[\\/]/).pop();
    return {
      filename: base || fallbackName || 'gemini_canvas_file',
      mimeType: String(file.mime || 'application/octet-stream'),
      dataBase64: btoa(bin),
      sizeBytes: bytes.length
    };
  }

  async function _captureGeneratedFilesInTabUnlocked(tabId, targets) {
    if (!Array.isArray(targets) || !targets.length) {
      return { files: [], errors: [] };
    }
    const directAnchors = [];
    const pageTargets = [];
    for (const t of targets) {
      if (t && t.kind === 'anchor' && /^https?:\/\//i.test(t.href || '')) {
        directAnchors.push(t);
      } else if (t && t.id) {
        pageTargets.push({
          id: String(t.id),
          filename: String(t.filename || 'gemini_file'),
          kind: String(t.kind || 'generated-file')
        });
      }
    }

    const files = [];
    const errors = [];

    for (const t of directAnchors) {
      try {
        const rec = await fetchGeneratedFileAsBase64(t.href, t.filename);
        rec.id = t.id || '';
        files.push(rec);
      } catch (e) {
        errors.push((t.filename || t.href) + ': ' + String(e && e.message || e));
      }
    }

    if (pageTargets.length) {
      // Snapshot BEFORE clicking so a newly created download is detectable.
      const baselineDownloadIds = await snapshotDownloadIds();
      const execRes = await chrome.scripting.executeScript({
        target: { tabId: tabId },
        world: 'MAIN',
        args: [pageTargets, MAX_GENERATED_FILE_BYTES],
        func: async function (items, maxBytes) {
          function sleep(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }
          function bufToB64(buf) {
            const bytes = new Uint8Array(buf);
            let bin = '';
            const chunk = 0x8000;
            for (let i = 0; i < bytes.length; i += chunk) {
              bin += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
            }
            return btoa(bin);
          }

          const blobMap = new Map();
          let pending = null;
          const origWinOpen = window.open;
          const origAnchorClick = HTMLAnchorElement.prototype.click;
          const origCreateObjUrl = URL.createObjectURL;

          URL.createObjectURL = function (obj) {
            const out = origCreateObjUrl.apply(this, arguments);
            try { if (obj && typeof obj.arrayBuffer === 'function') blobMap.set(out, obj); } catch (e) {}
            return out;
          };
          window.open = function (u) {
            const url = String(u || '');
            if (url) pending = { url: url, downloadAttr: '' };
            return { close: function () {}, focus: function () {}, closed: false };
          };
          HTMLAnchorElement.prototype.click = function () {
            const href = String(this.href || '');
            const dl = this.getAttribute('download') || '';
            if (href) {
              pending = { url: href, downloadAttr: dl };
              return;
            }
            return origAnchorClick.apply(this, arguments);
          };

          const results = [];
          try {
            for (const item of items) {
              pending = null;
              let el = null;
              const tagged = document.querySelectorAll('[data-gwb-file-id]');
              for (let ti = 0; ti < tagged.length; ti++) {
                if (tagged[ti].getAttribute('data-gwb-file-id') === item.id) {
                  el = tagged[ti];
                  break;
                }
              }
              if (!el) {
                results.push({ id: item.id, filename: item.filename, error: 'Element no longer on page' });
                continue;
              }
              if (item.kind === 'canvas-file') {
                // Canvas artifacts expose no download anchor: the only export path
                // is the panel's "导出" (Export) dropdown. Open it, pick the local
                // file-format item (skipping Drive upload), and capture whatever
                // download the page then triggers.
                const exportBtn = el.querySelector('button[aria-label*="导出"], button[aria-label*="Export" i]')
                  || el.querySelector('gem-button button');
                if (!exportBtn) {
                  results.push({ id: item.id, filename: item.filename, error: 'Canvas export button not found' });
                  continue;
                }
                const er = exportBtn.getBoundingClientRect();
                const eopts = {
                  bubbles: true, cancelable: true, composed: true, view: window,
                  clientX: er.left + er.width / 2, clientY: er.top + er.height / 2, button: 0
                };
                ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click'].forEach(function (evType) {
                  try { exportBtn.dispatchEvent(new MouseEvent(evType, eopts)); } catch (e) {}
                });
                await sleep(900);
                // Export items are <gem-menu-item role="menuitem" value="download_txt">.
                // Prefer the item that downloads locally (value starts with
                // "download_") and skip the Drive upload entry.
                let fmtItem = null;
                const menuSels = '.cdk-overlay-pane [role="menuitem"], .mat-mdc-menu-panel [role="menuitem"], [role="menu"] [role="menuitem"], .cdk-overlay-pane gem-menu-item';
                for (const mi of document.querySelectorAll(menuSels)) {
                  if (!mi.isConnected) continue;
                  const value = String(mi.getAttribute('value') || '');
                  const arial = String(mi.getAttribute('aria-label') || '');
                  const mtxt = String(mi.innerText || mi.textContent || '').trim();
                  if (/云端硬盘|Google Drive|Drive|upload/i.test(mtxt + ' ' + value + ' ' + arial)) continue;
                  if (/^download_/i.test(value) || /下载.*文件|Download/i.test(arial)) {
                    fmtItem = mi;
                    break;
                  }
                  if (!fmtItem && mtxt) fmtItem = mi;
                }
                if (!fmtItem) {
                  document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', code: 'Escape', bubbles: true }));
                  results.push({ id: item.id, filename: item.filename, error: 'Canvas export menu item not found' });
                  continue;
                }
                // Angular listens on the inner content, so hit the label/container too.
                const clickTargets = [fmtItem];
                const innerLabel = fmtItem.querySelector('.label, .label-container, gem-menu-item-content');
                if (innerLabel) clickTargets.push(innerLabel);
                for (const target of clickTargets) {
                  const mr = target.getBoundingClientRect();
                  const mopts = {
                    bubbles: true, cancelable: true, composed: true, view: window,
                    clientX: mr.left + mr.width / 2, clientY: mr.top + mr.height / 2, button: 0
                  };
                  for (const evType of ['pointerover', 'pointerenter', 'pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click']) {
                    const Ctor = evType.indexOf('pointer') === 0 && typeof PointerEvent === 'function' ? PointerEvent : MouseEvent;
                    try { target.dispatchEvent(new Ctor(evType, mopts)); } catch (e) {}
                  }
                  await sleep(200);
                  if (pending && pending.url) break;
                }
                // The export goes through chrome.downloads, which page JS (this
                // injected function) cannot observe. Mark the item and let the
                // service worker resolve the created download right after.
                if (pending && pending.url) {
                  // Rare: some canvases still emit a blob/anchor. Use it.
                } else {
                  results.push({ id: item.id, filename: item.filename, canvasExportTriggered: true });
                  continue;
                }
              } else if (el.tagName && el.tagName.toLowerCase() === 'a' && el.getAttribute('href')) {
                pending = { url: el.href, downloadAttr: el.getAttribute('download') || '' };
              } else {
                const btn = el.querySelector('gem-icon-button.download-icon-button button')
                  || el.querySelector('button')
                  || el.querySelector('.chip-lr')
                  || el;
                const r = btn.getBoundingClientRect();
                const opts = {
                  bubbles: true,
                  cancelable: true,
                  composed: true,
                  view: window,
                  clientX: r.left + r.width / 2,
                  clientY: r.top + r.height / 2,
                  button: 0
                };
                ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click'].forEach(function (evType) {
                  try { btn.dispatchEvent(new MouseEvent(evType, opts)); } catch (e) {}
                });
                const deadline = Date.now() + 4000;
                while (!pending && Date.now() < deadline) {
                  await sleep(50);
                }
              }

              if (!pending || !pending.url) {
                results.push({ id: item.id, filename: item.filename, error: 'No download URL captured from Gemini' });
                continue;
              }
              const capUrl = pending.url;
              const nameHint = pending.downloadAttr || item.filename;
              if (capUrl.indexOf('blob:') === 0) {
                try {
                  let blobObj = blobMap.get(capUrl);
                  if (!blobObj) {
                    const br = await fetch(capUrl);
                    blobObj = await br.blob();
                  }
                  if (blobObj.size > maxBytes) {
                    results.push({ id: item.id, filename: nameHint, error: 'File exceeds 50MB limit' });
                    continue;
                  }
                  const buf = await blobObj.arrayBuffer();
                  results.push({
                    id: item.id,
                    filename: nameHint,
                    mimeType: blobObj.type || 'application/octet-stream',
                    dataBase64: bufToB64(buf),
                    sizeBytes: buf.byteLength
                  });
                } catch (e) {
                  results.push({ id: item.id, filename: nameHint, error: String(e && e.message || e) });
                }
              } else if (capUrl.indexOf('data:') === 0) {
                const commaIdx = capUrl.indexOf(',');
                const header = commaIdx !== -1 ? capUrl.slice(0, commaIdx) : '';
                const b64Payload = commaIdx !== -1 ? capUrl.slice(commaIdx + 1) : '';
                const mm = header.match(/data:([^;]+);base64/i);
                if (mm && b64Payload) {
                  const estBytes = Math.floor(b64Payload.length * 0.75);
                  if (estBytes > maxBytes) {
                    results.push({ id: item.id, filename: nameHint, error: 'File exceeds 50MB limit' });
                  } else {
                    results.push({
                      id: item.id,
                      filename: nameHint,
                      mimeType: mm[1],
                      dataBase64: b64Payload,
                      sizeBytes: estBytes
                    });
                  }
                } else {
                  results.push({ id: item.id, filename: nameHint, error: 'Unsupported non-base64 data URI' });
                }
              } else {
                results.push({
                  id: item.id,
                  filename: nameHint,
                  downloadUrl: capUrl,
                  downloadAttr: pending.downloadAttr || ''
                });
              }
            }
          } finally {
            window.open = origWinOpen;
            HTMLAnchorElement.prototype.click = origAnchorClick;
            URL.createObjectURL = origCreateObjUrl;
          }
          return results;
        }
      });

      const rawResults = (execRes && execRes[0] && execRes[0].result) || [];
      for (const r of rawResults) {
        if (!r) continue;
        if (r.error) {
          errors.push((r.filename || r.id) + ': ' + r.error);
          continue;
        }
        if (r.dataBase64) {
          files.push({
            id: r.id,
            filename: r.filename || 'gemini_file',
            mimeType: r.mimeType || 'application/octet-stream',
            dataBase64: r.dataBase64,
            sizeBytes: Number(r.sizeBytes || 0)
          });
          continue;
        }
        if (r.downloadUrl) {
          try {
            const fetched = await fetchGeneratedFileAsBase64(r.downloadUrl, r.downloadAttr || r.filename);
            fetched.id = r.id;
            files.push(fetched);
          } catch (e) {
            errors.push((r.filename || r.id) + ': ' + String(e && e.message || e));
          }
          continue;
        }
        if (r.canvasExportTriggered) {
          try {
            const item = await waitForNewDownload(baselineDownloadIds, 15000);
            if (!item) throw new Error('no download appeared');
            if (item.id != null) baselineDownloadIds.add(item.id);
            const rec = await readChromeDownloadAsBase64(item, r.filename);
            rec.id = r.id;
            // rec.filename already comes from the file Chrome actually saved,
            // which is more accurate than the panel title collected from DOM.
            files.push(rec);
          } catch (e) {
            errors.push((r.filename || r.id) + ': ' + String(e && e.message || e));
          }
        }
      }
    }

    return { files: files, errors: errors };
  }

  /**
   * Scrapes official Gemini Web "Usage limits" without disturbing the active chat tab:
   * Opens a background tab to https://gemini.google.com/app, navigates/clicks Settings -> Usage limits
   * (or inspects usage DOM directly), extracts currentPct/currentReset/weeklyPct/weeklyReset,
   * and closes the temporary tab.
   */
  async function scrapeOfficialUsage() {
    // First try the active tab if it already shows the usage page / numbers.
    const activeTab = await findGeminiTab(false);
    const usageAccountPrefix = resolveTabAccountPrefix(activeTab);
    if (activeTab && activeTab.id) {
      try {
        const quick = await sendTabMessage(activeTab.id, { type: 'BRIDGE_SCRAPE_USAGE_INLINE' });
        if (quick && quick.ok && quick.found) return quick.usage;
      } catch (e) { /* ignore */ }
    }

    // Gemini's "Usage limits" menu item links to /usage (a real SPA route).
    // Navigating straight there is far more reliable than clicking through the
    // settings gear menu in a background tab (SPA menu clicks don't commit when
    // the tab is not focused). Open a background tab, load /usage, parse numbers.
    let tempTab = null;
    try {
      tempTab = await chrome.tabs.create({
        url: 'https://gemini.google.com' + usageAccountPrefix + '/usage',
        active: false
      });
      if (tempTab && tempTab.id != null) {
        tempInspectTabIds.add(tempTab.id);
      }
      await waitForTabComplete(tempTab.id, 20000);
      await new Promise(function (r) { setTimeout(r, 2500); });

      const results = await chrome.scripting.executeScript({
        target: { tabId: tempTab.id },
        func: async function () {
          function sleep(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }
          function norm(s) { return String(s || '').replace(/\s+/g, ' ').trim(); }

          function parseUsageText(text) {
            const cleaned = norm(text);
            if (!cleaned) return null;
            const result = { currentPct: null, currentReset: '', weeklyPct: null, weeklyReset: '', rawSnippet: '' };
            function extractSection(labelRe, stopRe) {
              const m = cleaned.match(labelRe);
              if (!m) return { pct: null, reset: '' };
              let slice = cleaned.slice(m.index + m[0].length, m.index + m[0].length + 140);
              if (stopRe) { const sm = slice.match(stopRe); if (sm) slice = slice.slice(0, sm.index); }
              const pctM = slice.match(/(\d{1,3})\s*%/);
              const resetM = slice.match(/((?:Resets?|重置|resets?)[^%\n]{1,50}?)(?=\s+\d{1,3}\s*%|\s+Get\s|\s+Upgrade|\s+Updated|$)/i);
              return { pct: pctM ? Number(pctM[1]) : null, reset: resetM ? norm(resetM[1]) : '' };
            }
            const curSec = extractSection(/(?:Current\s+usage|当前用量|当前使用量|本周期用量|当前额度)/i, /(?:Weekly\s+limit|每周限额|每周用量|每周额度)/i);
            const wkSec = extractSection(/(?:Weekly\s+limit|每周限额|每周用量|每周额度)/i, /(?:Get\s+\d+x|Upgrade|升级|AI\s+Ultra)/i);
            result.currentPct = curSec.pct; result.currentReset = curSec.reset;
            result.weeklyPct = wkSec.pct; result.weeklyReset = wkSec.reset;
            if (result.currentPct !== null || result.weeklyPct !== null) {
              const idx = cleaned.search(/Usage\s+limits|Current\s+usage|用量限额|用量限制|使用限额|使用限制/i);
              result.rawSnippet = idx >= 0 ? cleaned.slice(idx, idx + 320) : cleaned.slice(0, 320);
              return result;
            }
            return null;
          }

          // Poll for the usage page to render its numbers.
          for (let attempt = 0; attempt < 14; attempt++) {
            const parsed = parseUsageText(document.body ? document.body.innerText : '');
            if (parsed) return parsed;
            await sleep(500);
          }
          const allText = norm(document.body ? document.body.innerText : '');
          const pctBits = (allText.match(/[^。;；\n]{0,30}\d{1,3}\s*%[^。;；\n]{0,40}/g) || []).slice(0, 12);
          return {
            currentPct: null, currentReset: '', weeklyPct: null, weeklyReset: '', rawSnippet: '',
            note: 'Usage limits not found on /usage page (url=' + location.href + ', pctBits=' + JSON.stringify(pctBits) + '). Page: ' + allText.slice(0, 240)
          };
        }
      });

      const out = (results && results[0] && results[0].result) || {};
      out.fetchedAt = new Date().toISOString();
      return out;
    } finally {
      if (tempTab && tempTab.id) {
        tempInspectTabIds.delete(tempTab.id);
        try { await chrome.tabs.remove(tempTab.id); } catch (e) { /* ignore */ }
      }
    }
  }

  let lastConversations = [];

  async function listConversationsMerged(tab) {
    let domResp = null;
    let rpcResp = null;
    try {
      domResp = await ensureContentScriptAndSend(tab, { type: 'BRIDGE_LIST_CONVERSATIONS' });
    } catch (e) { domResp = null; }
    try {
      rpcResp = await listConversationsViaRpc(tab);
    } catch (e) { rpcResp = null; }

    const domItems = (domResp && Array.isArray(domResp.items)) ? domResp.items : [];
    const rpcItems = (rpcResp && Array.isArray(rpcResp.items)) ? rpcResp.items : [];
    let mergedItems = [];
    let source = 'dom';
    if (domItems.length) {
      const seenIds = new Set();
      const seenTitles = new Set();
      for (const it of domItems) {
        if (!it) continue;
        mergedItems.push(it);
        if (it.id) seenIds.add(String(it.id).toLowerCase());
        if (it.title) seenTitles.add(String(it.title).trim().toLowerCase());
      }
      let appendedRpc = false;
      for (const it of rpcItems) {
        if (!it) continue;
        const idKey = it.id ? String(it.id).toLowerCase() : '';
        const titleKey = it.title ? String(it.title).trim().toLowerCase() : '';
        if (idKey && seenIds.has(idKey)) continue;
        if (!idKey && titleKey && seenTitles.has(titleKey)) continue;
        if (idKey) seenIds.add(idKey);
        if (titleKey) seenTitles.add(titleKey);
        mergedItems.push(it);
        appendedRpc = true;
      }
      source = appendedRpc ? 'dom+rpc' : 'dom';
    } else if (rpcItems.length) {
      mergedItems = rpcItems;
      source = 'rpc';
    }
    const ok = mergedItems.length > 0 || !!(domResp && domResp.ok) || !!(rpcResp && rpcResp.ok);
    const currentUrl = (domResp && domResp.currentUrl) || (rpcResp && rpcResp.currentUrl) || (tab && tab.url) || '';
    const errText = ok ? '' : ((domResp && domResp.error) || (rpcResp && rpcResp.error) || '');
    return { ok: ok, items: mergedItems, currentUrl: currentUrl, source: source, error: errText };
  }

  async function saveCachedConversations(items) {
    lastConversations = Array.isArray(items) ? items : [];
    try {
      if (chrome && chrome.storage && chrome.storage.session && typeof chrome.storage.session.set === 'function') {
        await chrome.storage.session.set({ [CONVERSATIONS_CACHE_KEY]: lastConversations });
      }
    } catch (e) { /* ignore */ }
  }

  async function loadCachedConversations() {
    if (lastConversations.length) return lastConversations;
    try {
      if (chrome && chrome.storage && chrome.storage.session && typeof chrome.storage.session.get === 'function') {
        const res = await chrome.storage.session.get([CONVERSATIONS_CACHE_KEY]);
        if (res && Array.isArray(res[CONVERSATIONS_CACHE_KEY]) && res[CONVERSATIONS_CACHE_KEY].length) {
          lastConversations = res[CONVERSATIONS_CACHE_KEY];
        }
      }
    } catch (e) { /* ignore */ }
    return lastConversations;
  }

  let cachedRpcMeta = { at: '', bl: '', fSid: '', accountPrefix: '', fetchedAt: 0 };
  const RPC_META_TTL_MS = 10 * 60 * 1000;

  function resolveTabAccountPrefix(tab) {
    const parser = root.GWB_RPC_PARSER;
    const urlStr = (tab && tab.url) || lastTabInfo.url || '';
    if (parser && typeof parser.extractAccountPrefix === 'function') {
      return parser.extractAccountPrefix(urlStr);
    }
    const m = String(urlStr).match(/^https?:\/\/(?:[^/]+\.)?gemini\.google\.com(\/u\/\d+)(?:\/|$)/i);
    return m ? m[1] : '';
  }

  async function getGeminiRpcMeta(tab, forceRefresh) {
    const now = Date.now();
    const accountPrefix = resolveTabAccountPrefix(tab);
    if (
      !forceRefresh &&
      cachedRpcMeta.at &&
      cachedRpcMeta.accountPrefix === accountPrefix &&
      (now - cachedRpcMeta.fetchedAt < RPC_META_TTL_MS)
    ) {
      return cachedRpcMeta;
    }
    if (tab && tab.id) {
      try {
        const res = await ensureContentScriptAndSend(tab, { type: 'BRIDGE_GET_RPC_META' });
        if (res && res.ok && res.meta && res.meta.at) {
          cachedRpcMeta = {
            at: String(res.meta.at),
            bl: String(res.meta.bl || ''),
            fSid: String(res.meta.fSid || ''),
            accountPrefix: accountPrefix,
            fetchedAt: now
          };
          return cachedRpcMeta;
        }
      } catch (e) { /* fall through to HTML fetch */ }
    }
    const parser = root.GWB_RPC_PARSER;
    if (parser && typeof parser.extractSessionMetaFromHtml === 'function' && typeof fetch === 'function') {
      try {
        const resp = await fetch('https://gemini.google.com' + accountPrefix + '/app', { credentials: 'include' });
        if (resp && resp.ok) {
          const html = await resp.text();
          const parsed = parser.extractSessionMetaFromHtml(html);
          if (parsed && parsed.at) {
            cachedRpcMeta = {
              at: parsed.at,
              bl: parsed.bl || '',
              fSid: parsed.fSid || '',
              accountPrefix: accountPrefix,
              fetchedAt: now
            };
            return cachedRpcMeta;
          }
        }
      } catch (e) { /* ignore */ }
    }
    return null;
  }

  async function callGeminiBatchExecute(rpcId, payloadArray, tab) {
    const parser = root.GWB_RPC_PARSER;
    if (!parser || typeof fetch !== 'function') return null;
    // Risk-control gate: when Google is challenging this session or has started throttling,
    // re-issuing batchexecute calls is what turns a soft limit into a real block. Refuse here
    // and let the caller fall back to a plain DOM read (or report "not available").
    if (riskControlHoldUntil > Date.now()) return null;
    const accountPrefix = resolveTabAccountPrefix(tab);

    // Two attempts total, but the retry is *delayed*: a 401/403 is Google telling us to back
    // off, so hammering it again immediately (the old behaviour) is the worst possible reply.
    for (let attempt = 0; attempt < 2; attempt++) {
      if (attempt > 0) {
        const waitMs = RPC_RETRY_BACKOFF_MS;
        await new Promise(function (r) { setTimeout(r, waitMs); });
      }
      const meta = await getGeminiRpcMeta(tab, attempt > 0);
      if (!meta || !meta.at) return null;

      const qs = new URLSearchParams({
        rpcids: rpcId,
        'source-path': accountPrefix + '/app',
        rt: 'c'
      });
      if (meta.bl) qs.set('bl', meta.bl);
      if (meta.fSid) qs.set('f.sid', meta.fSid);

      const freq = JSON.stringify([[[rpcId, JSON.stringify(payloadArray), null, 'generic']]]);
      const body = 'f.req=' + encodeURIComponent(freq) + '&at=' + encodeURIComponent(meta.at) + '&';

      try {
        const resp = await fetchWithTimeout(
          'https://gemini.google.com' + accountPrefix + '/_/BardChatUi/data/batchexecute?' + qs.toString(),
          {
            method: 'POST',
            credentials: 'include',
            headers: { 'Content-Type': 'application/x-www-form-urlencoded;charset=UTF-8' },
            body: body
          },
          30000,
          'batchexecute'
        );
        const finalUrl = String((resp && resp.url) || '');
        if (/\/sorry(?:\/|\?|$)|captcha|signin\/challenge/i.test(finalUrl)) {
          enterRiskControlHold('batchexecute redirected to a challenge page');
          return null;
        }
        if (!resp || !resp.ok) {
          // Google batchexecute returns 400 (as well as 401/403) when SNlM0e is stale or account switched.
          if (resp && (resp.status === 400 || resp.status === 401 || resp.status === 403)) {
            cachedRpcMeta = { at: '', bl: '', fSid: '', accountPrefix: '', fetchedAt: 0 };
            // 401/403 is the risk-control signal (stale 400 is usually just a session rotate).
            // Either way, do not retry a second time: one delayed attempt already happened.
            if (resp.status === 401 || resp.status === 403) {
              enterRiskControlHold('batchexecute HTTP ' + resp.status);
              return null;
            }
            if (attempt === 0) continue;
          }
          if (resp && resp.status === 429) {
            enterRiskControlHold('batchexecute HTTP 429');
          }
          return null;
        }
        return await resp.text();
      } catch (e) {
        return null;
      }
    }
    return null;
  }

  async function listConversationsViaRpc(tab) {
    const parser = root.GWB_RPC_PARSER;
    if (!parser || typeof parser.parseBatchConversationsList !== 'function') return null;
    const raw = await callGeminiBatchExecute('MaZiqc', [25, null, [0, null, 1]], tab);
    if (!raw) return null;
    const accountPrefix = resolveTabAccountPrefix(tab);
    const activeId = lastTabInfo.conversationId || extractConvIdFromUrl((tab && tab.url) || '');
    const items = parser.parseBatchConversationsList(raw, activeId, accountPrefix);
    if (!items || !items.length) return null;
    return { ok: true, items: items, currentUrl: (tab && tab.url) || '', source: 'rpc' };
  }

  async function readConversationTurnsViaRpc(convId, tab) {
    const parser = root.GWB_RPC_PARSER;
    if (!parser || typeof parser.parseBatchConversationTurns !== 'function') return null;
    const cleanId = parser.normalizeConvId(convId);
    if (!cleanId) return null;
    const raw = await callGeminiBatchExecute('hNvQHb', ['c_' + cleanId, 20, null, 1, [0], [4], null, 1], tab);
    if (!raw) return null;
    const accountPrefix = resolveTabAccountPrefix(tab);
    const parsed = parser.parseBatchConversationTurns(raw, cleanId, accountPrefix);
    if (!parsed || !parsed.ok) return null;
    parsed.source = 'rpc';
    return parsed;
  }

  function extractConvIdFromUrl(urlStr) {
    const m = String(urlStr || '').match(/\/app\/([a-zA-Z0-9_-]{6,})/);
    return m ? m[1] : '';
  }

  function resolveConversationMatch(targetRaw, list, accountPrefix) {
    const target = String(targetRaw || '').trim();
    if (!target || !Array.isArray(list)) return null;
    if (/^\d+$/.test(target)) {
      const idx = parseInt(target, 10) - 1;
      if (idx >= 0 && idx < list.length) return list[idx];
      return null;
    }
    const urlMatch = target.match(/^https?:\/\/(?:[^/]+\.)?gemini\.google\.com(?:\/u\/\d+)?\/app\/([a-zA-Z0-9_-]{6,})/i);
    if (urlMatch) {
      const id = urlMatch[1];
      const existing = list.find(function (c) { return c.id && c.id.toLowerCase() === id.toLowerCase(); });
      return existing || { id: id, title: target, url: target };
    }
    const tl = target.toLowerCase();
    const matched = list.find(function (c) { return c.id && c.id.toLowerCase() === tl; })
      || list.find(function (c) { return c.title && c.title.toLowerCase().indexOf(tl) !== -1; })
      || null;
    if (matched) return matched;
    const bareIdMatch = target.match(/^(?:c_)?([0-9a-f]{12,32})$/i);
    if (bareIdMatch) {
      const cleanId = bareIdMatch[1];
      const prefix = typeof accountPrefix === 'string' ? accountPrefix : '';
      return {
        id: cleanId,
        title: cleanId,
        url: 'https://gemini.google.com' + prefix + '/app/' + cleanId
      };
    }
    return null;
  }

  async function waitForHydratedProgress(tabObj, opts) {
    const exact = !!(opts && opts.exact);
    const includeTurns = exact || !!(opts && opts.includeTurns);
    const full = exact || includeTurns || !!(opts && opts.full);
    const timeoutMs = Number((opts && opts.timeoutMs) || 12000);
    const expectedConvId = String((opts && opts.expectedConvId) || '');
    const excludeConvId = String((opts && opts.excludeConvId) || '');
    const requireAnswer = !!(opts && opts.requireAnswer);
    const deadline = Date.now() + timeoutMs;
    let latestProg = null;
    let respWithoutAnswerSince = 0;

    const matchesExpected = function (p) {
      if (!p || !p.ok) return false;
      if (expectedConvId) return p.conversationId === expectedConvId;
      if (excludeConvId && p.conversationId && p.conversationId === excludeConvId) return false;
      return true;
    };

    const snapshotSignature = function (p) {
      if (!p) return '';
      return [
        String(p.conversationId || ''),
        String(p.userTurnCount || 0),
        String(p.responseCount || 0),
        String(p.answerChars || (p.answerPreview ? p.answerPreview.length : 0)),
        String(p.lastUserPrompt || '').length
      ].join('|');
    };

    while (Date.now() < deadline) {
      try {
        const p = await ensureContentScriptAndSend(tabObj, {
          type: 'BRIDGE_CONVERSATION_PROGRESS',
          payload: { full: full, exact: exact, includeTurns: includeTurns }
        });
        if (matchesExpected(p)) {
          latestProg = p;
          const hasAnswer = !!(p.answerPreview || Number(p.answerChars || 0) > 0);
          const hasTurns = p.userTurnCount > 0 || p.responseCount > 0;
          let ready = false;
          if (requireAnswer) {
            if (hasAnswer) {
              ready = true;
            } else if (hasTurns) {
              if (!respWithoutAnswerSince) respWithoutAnswerSince = Date.now();
              if (Date.now() - respWithoutAnswerSince >= 2500) ready = true;
            }
          } else if (hasTurns) {
            ready = true;
          }

          if (ready) {
            let prevSig = snapshotSignature(p);
            const maxChecks = exact ? 3 : 1;
            for (let settleIdx = 0; settleIdx < maxChecks; settleIdx++) {
              await new Promise(function (r) { setTimeout(r, 450); });
              const settled = await ensureContentScriptAndSend(tabObj, {
                type: 'BRIDGE_CONVERSATION_PROGRESS',
                payload: { full: full, exact: exact, includeTurns: includeTurns }
              });
              if (matchesExpected(settled)) {
                latestProg = settled;
                const nextSig = snapshotSignature(settled);
                if (nextSig === prevSig || settled.isGenerating) {
                  break;
                }
                prevSig = nextSig;
              } else {
                break;
              }
            }
            break;
          }
        }
      } catch (e) { /* wait for content script hydration */ }
      await new Promise(function (r) { setTimeout(r, 400); });
    }
    if (!latestProg) {
      try {
        const fallback = await ensureContentScriptAndSend(tabObj, {
          type: 'BRIDGE_CONVERSATION_PROGRESS',
          payload: { full: full, exact: exact, includeTurns: includeTurns }
        });
        if (matchesExpected(fallback)) {
          latestProg = fallback;
        }
      } catch (e) { /* ignore */ }
    }
    return latestProg;
  }

  async function inspectConversationProgress(msg) {
    await slotTabsReady;
    const target = String((msg && msg.target) || '').trim();
    const reqSlotId = String((msg && msg.slotId) || '').trim();
    const slotRec = reqSlotId ? slotTabs.get(reqSlotId) : null;
    const explicitTabId = Number(msg && msg.tabId) || (slotRec && Number(slotRec.tabId)) || 0;
    const exact = !!(msg && msg.exact);
    const includeTurns = exact || !!(msg && msg.includeTurns);
    const full = exact || includeTurns || !!(msg && msg.full);
    const openIfClosed = !(msg && msg.openIfClosed === false);

    const allTabs = await chrome.tabs.query({
      url: ['https://gemini.google.com/*', 'https://*.gemini.google.com/*']
    });
    const appTabs = (allTabs || []).filter(function (t) {
      return /^https:\/\/([^/]+\.)?gemini\.google\.com(?:\/u\/\d+)?\/app(?:[/?#]|$)/i.test(t.url || '');
    });
    const primaryTab = await findGeminiTab(false);

    if (!target && explicitTabId > 0) {
      let slotTab = (allTabs || []).find(function (t) { return t && t.id === explicitTabId; }) || null;
      if (!slotTab) {
        try {
          const fetched = await chrome.tabs.get(explicitTabId);
          if (fetched && fetched.id) slotTab = fetched;
        } catch (e) { /* tab closed */ }
      }
      if (!slotTab || !slotTab.id) {
        return {
          ok: false,
          phase: 'no_tab',
          source: 'slot_tab',
          tabId: explicitTabId,
          error: 'Slot tab ' + explicitTabId + ' is no longer open.'
        };
      }
      const prog = await ensureContentScriptAndSend(slotTab, {
        type: 'BRIDGE_CONVERSATION_PROGRESS',
        payload: { full: full, exact: exact, includeTurns: includeTurns }
      });
      return {
        ok: !!(prog && prog.ok),
        phase: (prog && prog.phase) || 'unknown',
        source: (primaryTab && slotTab.id === primaryTab.id) ? 'active_tab' : 'slot_tab',
        tabId: slotTab.id,
        tabActive: !!slotTab.active,
        matchedConversation: null,
        progress: prog || {},
        error: (prog && prog.error) || ''
      };
    }

    if (!target) {
      if (!primaryTab || !primaryTab.id) {
        return {
          ok: false,
          phase: 'no_tab',
          source: 'none',
          error: 'No active https://gemini.google.com/app tab found.'
        };
      }
      const prog = await ensureContentScriptAndSend(primaryTab, {
        type: 'BRIDGE_CONVERSATION_PROGRESS',
        payload: { full: full, exact: exact, includeTurns: includeTurns }
      });
      return {
        ok: !!(prog && prog.ok),
        phase: (prog && prog.phase) || 'unknown',
        source: 'active_tab',
        tabId: primaryTab.id,
        tabActive: !!primaryTab.active,
        matchedConversation: null,
        progress: prog || {},
        error: (prog && prog.error) || ''
      };
    }

    const urlMatch = target.match(/^https?:\/\/(?:[^/]+\.)?gemini\.google\.com(\/u\/\d+)?\/app\/([a-zA-Z0-9_-]{6,})/i);
    const rawDirectId = urlMatch ? urlMatch[2] : (/^(?:c_)?[0-9a-f]{10,}$/i.test(target) ? target : '');
    const directId = rawDirectId.replace(/^c_/i, '');

    let matchedTab = null;
    if (directId) {
      matchedTab = appTabs.find(function (t) {
        return extractConvIdFromUrl(t.url).toLowerCase() === directId.toLowerCase();
      }) || null;
    } else if (!/^\d+$/.test(target)) {
      const tl = target.toLowerCase();
      matchedTab = appTabs.find(function (t) {
        const cleanedTitle = String(t.title || '')
          .replace(/^(?:Google\s+)?Gemini\s*[-–|:]\s*/i, '')
          .replace(/\s*[-–|:]\s*(?:Google\s+)?Gemini$/i, '')
          .trim()
          .toLowerCase();
        return cleanedTitle && !/^(?:google\s+)?gemini$/i.test(cleanedTitle) && cleanedTitle.indexOf(tl) !== -1;
      }) || null;
    }

    let chosen = null;
    if (!matchedTab) {
      if (primaryTab && primaryTab.id) {
        const shouldRefresh = !lastConversations.length
          || /^\d+$/.test(target)
          || !resolveConversationMatch(target, lastConversations);
        if (shouldRefresh) {
          try {
            const lr = await ensureContentScriptAndSend(primaryTab, { type: 'BRIDGE_LIST_CONVERSATIONS' });
            if (lr && Array.isArray(lr.items)) {
              lastConversations = lr.items;
            }
          } catch (e) { /* ignore */ }
        }
      }
      chosen = resolveConversationMatch(target, lastConversations);
      if (chosen && chosen.id) {
        matchedTab = appTabs.find(function (t) {
          return extractConvIdFromUrl(t.url).toLowerCase() === String(chosen.id).toLowerCase();
        }) || null;
      }
    }

    if (matchedTab && matchedTab.id) {
      const prog = await ensureContentScriptAndSend(matchedTab, {
        type: 'BRIDGE_CONVERSATION_PROGRESS',
        payload: { full: full, exact: exact, includeTurns: includeTurns }
      });
      return {
        ok: !!(prog && prog.ok),
        phase: (prog && prog.phase) || 'unknown',
        source: (primaryTab && matchedTab.id === primaryTab.id) ? 'active_tab' : 'open_tab',
        tabId: matchedTab.id,
        tabActive: !!matchedTab.active,
        matchedConversation: chosen || {
          id: (prog && prog.conversationId) || extractConvIdFromUrl(matchedTab.url),
          title: (prog && prog.title) || matchedTab.title || '',
          url: matchedTab.url || ''
        },
        progress: prog || {},
        error: (prog && prog.error) || ''
      };
    }

    const acctPrefix = (urlMatch && urlMatch[1])
      || (primaryTab && primaryTab.url && (String(primaryTab.url).match(/\/u\/\d+/) || [''])[0])
      || '';
    const targetUrl = (chosen && chosen.url)
      || (directId ? ('https://gemini.google.com' + acctPrefix + '/app/' + directId) : '');
    if (!targetUrl) {
      return {
        ok: false,
        phase: 'not_found',
        source: 'none',
        matchedConversation: chosen,
        error: 'No matching conversation found for "' + target + '". Run /history to see recent conversations.'
      };
    }
    if (!openIfClosed) {
      return {
        ok: false,
        phase: 'not_open',
        source: 'none',
        matchedConversation: chosen,
        error: 'Conversation "' + target + '" is not currently open in any browser tab.'
      };
    }

    const expectedInspectId = directId || (chosen && chosen.id) || '';
    if (expectedInspectId) {
      try {
        const rpcProg = await readConversationTurnsViaRpc(expectedInspectId, primaryTab);
        if (rpcProg && rpcProg.ok) {
          return {
            ok: true,
            phase: rpcProg.phase || 'completed',
            source: 'rpc',
            tabId: null,
            tabActive: false,
            matchedConversation: chosen || {
              id: rpcProg.conversationId || expectedInspectId,
              title: '',
              url: targetUrl
            },
            progress: {
              ok: true,
              url: rpcProg.url || targetUrl,
              conversationId: rpcProg.conversationId || expectedInspectId,
              title: (chosen && chosen.title) || '',
              phase: rpcProg.phase || 'completed',
              isGenerating: false,
              userTurnCount: rpcProg.userTurnCount || 0,
              responseCount: rpcProg.responseCount || 0,
              lastUserPrompt: rpcProg.lastUserPrompt || '',
              thoughtHeader: rpcProg.thoughtHeader || '',
              answerPreview: rpcProg.lastReply || '',
              answerChars: rpcProg.lastReplyChars || 0,
              turns: includeTurns && Array.isArray(rpcProg.turns)
                ? rpcProg.turns.map(function (t, i) {
                    return {
                      turnIndex: i + 1,
                      userPrompt: String((t && t.userPrompt) || ''),
                      thoughtHeader: (t && t.thought) ? String(t.thought).split('\n')[0].trim().slice(0, 140) : '',
                      thought: String((t && t.thought) || ''),
                      assistantReply: String((t && t.assistantReply) || ''),
                      generatedFiles: [],
                      hasImages: 0,
                      toolCards: [],
                      status: (t && t.assistantReply) ? 'completed' : 'empty'
                    };
                  })
                : undefined
            },
            error: ''
          };
        }
      } catch (e) { /* fall back to temp tab */ }
    }

    let tempTab = null;
    try {
      tempTab = await chrome.tabs.create({ url: targetUrl, active: false });
      if (!tempTab || !tempTab.id) {
        throw new Error('Failed to open temporary inspection tab.');
      }
      tempInspectTabIds.add(tempTab.id);
      await waitForTabComplete(tempTab.id, 15000, expectedInspectId);
      const latestProg = await waitForHydratedProgress(tempTab, {
        full: full,
        exact: exact,
        includeTurns: includeTurns,
        expectedConvId: expectedInspectId,
        timeoutMs: 12000
      });
      return {
        ok: !!(latestProg && latestProg.ok),
        phase: (latestProg && latestProg.phase) || 'unknown',
        source: 'temp_tab',
        tabId: tempTab.id,
        tabActive: false,
        matchedConversation: chosen || {
          id: (latestProg && latestProg.conversationId) || directId,
          title: (latestProg && latestProg.title) || '',
          url: targetUrl
        },
        progress: latestProg || {},
        error: (latestProg && latestProg.error) || ''
      };
    } finally {
      if (tempTab && tempTab.id) {
        tempInspectTabIds.delete(tempTab.id);
        try { await chrome.tabs.remove(tempTab.id); } catch (e) { /* ignore */ }
      }
    }
  }

  async function handleBridgeCommand(msg) {
    if (!msg || typeof msg !== 'object') return;
    const type = msg.type;

    if (type === 'PONG') {
      return;
    }

    if (type === 'GET_STATUS') {
      await sendHello({ requestId: msg.requestId || null });
      return;
    }

    if (type === 'FETCH_OFFICIAL_USAGE') {
      try {
        const usage = await scrapeOfficialUsage();
        wsSend({
          type: 'OFFICIAL_USAGE',
          requestId: msg.requestId || null,
          currentPct: usage.currentPct,
          currentReset: usage.currentReset || '',
          weeklyPct: usage.weeklyPct,
          weeklyReset: usage.weeklyReset || '',
          rawSnippet: usage.rawSnippet || '',
          note: usage.note || '',
          fetchedAt: usage.fetchedAt || new Date().toISOString()
        });
      } catch (err) {
        wsSend({
          type: 'OFFICIAL_USAGE',
          requestId: msg.requestId || null,
          error: String(err && err.message || err),
          fetchedAt: new Date().toISOString()
        });
      }
      return;
    }

    if (type === 'RELOAD_EXTENSION') {
      wsSend({ type: 'RELOAD_ACK', requestId: msg.requestId || null, ok: true });
      setTimeout(function () { chrome.runtime.reload(); }, 150);
      return;
    }

    if (type === 'INSPECT_CONVERSATION_PROGRESS') {
      try {
        const res = await inspectConversationProgress(msg);
        wsSend(Object.assign({
          type: 'CONVERSATION_PROGRESS',
          requestId: msg.requestId || null
        }, res));
      } catch (err) {
        wsSend({
          type: 'CONVERSATION_PROGRESS',
          requestId: msg.requestId || null,
          ok: false,
          phase: 'error',
          error: String(err && err.message || err)
        });
      }
      return;
    }

    if (type === 'ENSURE_SLOT_WINDOW') {
      try {
        const res = await ensureSlotWindow(msg);
        wsSend(Object.assign({
          type: 'SLOT_WINDOW_READY',
          requestId: msg.requestId || null
        }, res));
      } catch (err) {
        wsSend({
          type: 'SLOT_WINDOW_READY',
          requestId: msg.requestId || null,
          ok: false,
          slotId: String((msg && msg.slotId) || ''),
          error: String((err && err.message) || err)
        });
      }
      return;
    }

    if (type === 'CLOSE_SLOT_WINDOW') {
      const res = await closeSlotWindow(msg);
      wsSend(Object.assign({
        type: 'SLOT_WINDOW_CLOSED',
        requestId: msg.requestId || null
      }, res));
      return;
    }

    const tab = await resolveCommandTab(msg, type === 'NEW_CHAT' || type === 'SEND_PROMPT');
    const isSecondarySlotTab = !!(tab && tab.id && slotTabIds.has(tab.id));
    if (!tab || !tab.id) {
      if (msg.turnId) {
        wsSend({
          type: 'TURN_ERROR',
          turnId: msg.turnId,
          code: 'no_tab',
          error: 'No https://gemini.google.com tab found in Chrome profile.'
        });
      } else if (msg.requestId) {
        wsSend({
          type: 'COMMAND_ERROR',
          requestId: msg.requestId,
          error: 'No https://gemini.google.com tab found.'
        });
      }
      return;
    }

    try {
      // Ensure the Gemini tab is the active tab within its dedicated browser window
      // (does NOT steal OS foreground focus from agy CLI, but guarantees composer/popover DOM works!)
      if (!tab.active && (type === 'SEND_PROMPT' || type === 'LIST_MODELS' || type === 'SWITCH_MODEL' || type === 'SWITCH_THINKING' || type === 'SWITCH_CHAT_MODE' || type === 'INSPECT_DOM' || type === 'UPLOAD_ONLY' || type === 'NEW_CHAT' || type === 'DOWNLOAD_GENERATED_FILES')) {
        try {
          await chrome.tabs.update(tab.id, { active: true });
          await new Promise(function (r) { setTimeout(r, 250); });
        } catch (e) { /* ignore */ }
      }

      if (type === 'SEND_PROMPT') {
        await ensureContentScriptAndSend(tab, {
          type: 'BRIDGE_SEND_PROMPT',
          payload: msg
        });
      } else if (type === 'UPLOAD_ONLY') {
        const resp = await ensureContentScriptAndSend(tab, {
          type: 'BRIDGE_UPLOAD_ONLY',
          payload: msg
        });
        wsSend({
          type: 'UPLOAD_RESULT',
          requestId: msg.requestId || null,
          ok: !!(resp && resp.ok),
          error: (resp && resp.error) || ''
        });
      } else if (type === 'NEW_CHAT') {
        let resp = await ensureContentScriptAndSend(tab, {
          type: 'BRIDGE_NEW_CHAT',
          payload: msg
        });
        // If the sidebar New Chat button wasn't found or didn't reset cleanly,
        // navigate directly to /app and wait until the fresh editor is ready.
        if (!resp || !resp.ok) {
          try {
            const acctPrefix = resolveTabAccountPrefix(tab);
            const appUrl = 'https://gemini.google.com' + acctPrefix + '/app';
            await chrome.tabs.update(tab.id, { url: appUrl });
            await waitForTabComplete(tab.id, 20000);
            const deadline = Date.now() + 20000;
            while (Date.now() < deadline) {
              const current = await chrome.tabs.get(tab.id);
              if (/^https:\/\/gemini\.google\.com(?:\/u\/\d+)?\/app\/?(?:[?#]|$)/i.test(current.url || '')) {
                try {
                  const status = await ensureContentScriptAndSend(current, { type: 'BRIDGE_DOM_STATUS' });
                  if (status && status.editorReady && status.userTurns === 0) {
                    resp = { ok: true, url: current.url };
                    break;
                  }
                } catch (e) { /* wait for the page's content script */ }
              }
              await new Promise(function (r) { setTimeout(r, 400); });
            }
          } catch (e) { /* report the original failure */ }
        }
        if (resp && resp.ok && !isSecondarySlotTab) {
          lastTabInfo.url = resp.url || ('https://gemini.google.com' + resolveTabAccountPrefix(tab) + '/app');
          lastTabInfo.conversationId = '';
          lastTabInfo.conversationTitle = 'New Chat';
          lastTabInfo.isNewChat = true;
        }
        const newOk = !!(resp && resp.ok);
        wsSend({
          type: 'NEW_CHAT_DONE',
          requestId: msg.requestId || null,
          ok: newOk,
          url: (resp && resp.url) || tab.url || '',
          conversationId: newOk ? '' : (lastTabInfo.conversationId || ''),
          conversationTitle: newOk ? 'New Chat' : (lastTabInfo.conversationTitle || ''),
          isNewChat: newOk,
          error: (resp && resp.error) || ''
        });
      } else if (type === 'LIST_MODELS') {
        const resp = await ensureContentScriptAndSend(tab, {
          type: 'BRIDGE_LIST_MODELS',
          payload: msg
        });
        if (resp && resp.ok) {
          lastTabInfo.activeModel = resp.activeModel || lastTabInfo.activeModel;
          lastTabInfo.availableModels = resp.models || [];
        }
        wsSend({
          type: 'MODELS_LIST',
          requestId: msg.requestId || null,
          activeModel: (resp && resp.activeModel) || lastTabInfo.activeModel || '',
          models: (resp && resp.models) || [],
          error: (resp && resp.error) || ''
        });
      } else if (type === 'SWITCH_MODEL') {
        const resp = await ensureContentScriptAndSend(tab, {
          type: 'BRIDGE_SWITCH_MODEL',
          payload: msg
        });
        if (resp && resp.ok && resp.activeModel) {
          lastTabInfo.activeModel = resp.activeModel;
        }
        if (resp && Array.isArray(resp.models) && resp.models.length) {
          lastTabInfo.availableModels = resp.models;
        }
        wsSend({
          type: 'MODELS_LIST',
          requestId: msg.requestId || null,
          switched: !!(resp && resp.switched),
          activeModel: (resp && resp.activeModel) || lastTabInfo.activeModel || '',
          models: (resp && resp.models) || lastTabInfo.availableModels || [],
          error: (resp && resp.error) || ''
        });
      } else if (type === 'SWITCH_THINKING') {
        const resp = await ensureContentScriptAndSend(tab, {
          type: 'BRIDGE_SWITCH_THINKING',
          payload: msg
        });
        if (resp && resp.thinkingLevel !== undefined) {
          lastTabInfo.thinkingLevel = resp.thinkingLevel;
        }
        if (resp && resp.activeModel) {
          lastTabInfo.activeModel = resp.activeModel;
        }
        if (resp && Array.isArray(resp.levels) && resp.levels.length) {
          lastTabInfo.availableThinkingLevels = resp.levels;
        }
        wsSend({
          type: 'THINKING_RESULT',
          requestId: msg.requestId || null,
          ok: !!(resp && resp.ok),
          switched: !!(resp && resp.switched),
          activeModel: (resp && resp.activeModel) || lastTabInfo.activeModel || '',
          thinkingLevel: (resp && resp.thinkingLevel) || lastTabInfo.thinkingLevel || '',
          levels: (resp && resp.levels) || lastTabInfo.availableThinkingLevels || [],
          error: (resp && resp.error) || ''
        });
      } else if (type === 'SWITCH_CHAT_MODE') {
        let resp = await ensureContentScriptAndSend(tab, {
          type: 'BRIDGE_SWITCH_CHAT_MODE',
          payload: msg
        });
        // If we were inside an existing chat (/app/<id>) and New Chat button wasn't visible,
        // navigate the tab directly to https://gemini.google.com/app and retry cleanly!
        if (resp && !resp.ok && resp.needsNavigateToApp) {
          await chrome.tabs.update(tab.id, { url: 'https://gemini.google.com' + resolveTabAccountPrefix(tab) + '/app' });
          await waitForTabComplete(tab.id, 15000);
          await new Promise(function (r) { setTimeout(r, 1400); });
          const freshTab = await chrome.tabs.get(tab.id);
          resp = await ensureContentScriptAndSend(freshTab, {
            type: 'BRIDGE_SWITCH_CHAT_MODE',
            payload: msg
          });
        }
        if (resp && resp.ok && resp.chatMode) {
          lastTabInfo.chatMode = resp.chatMode;
        }
        wsSend({
          type: 'CHAT_MODE_RESULT',
          requestId: msg.requestId || null,
          ok: !!(resp && resp.ok),
          chatMode: (resp && resp.chatMode) || lastTabInfo.chatMode || '',
          error: (resp && resp.error) || ''
        });
      } else if (type === 'LIST_CONVERSATIONS') {
        const merged = await listConversationsMerged(tab);
        if (merged.items.length) {
          await saveCachedConversations(merged.items);
        }
        wsSend({
          type: 'CONVERSATIONS_LIST',
          requestId: msg.requestId || null,
          ok: merged.ok,
          items: merged.items,
          currentUrl: merged.currentUrl,
          source: merged.source,
          error: merged.error
        });
      } else if (type === 'OPEN_CONVERSATION') {
        const target = String(msg.target || '').trim();
        let list = await loadCachedConversations();
        if (!list.length) {
          const lr = await listConversationsMerged(tab);
          if (lr && Array.isArray(lr.items) && lr.items.length) {
            list = lr.items;
            await saveCachedConversations(list);
          }
        }
        const openAcctPrefix = resolveTabAccountPrefix(tab);
        let chosen = resolveConversationMatch(target, list, openAcctPrefix);
        if (!chosen && list.length) {
          // 缓存会话列表未命中时主动刷新一次（合并 DOM + RPC），避免漏掉新会话或仅存在于 RPC 的旧会话
          const lr2 = await listConversationsMerged(tab);
          if (lr2 && Array.isArray(lr2.items) && lr2.items.length) {
            list = lr2.items;
            await saveCachedConversations(list);
            chosen = resolveConversationMatch(target, list, openAcctPrefix);
          }
        }
        if (!chosen) {
          wsSend({
            type: 'CONVERSATION_OPENED',
            requestId: msg.requestId || null,
            ok: false,
            error: 'No matching conversation found for "' + target + '". Run /history first to see numbered chats.'
          });
        } else if (msg.readOnly) {
          // Strict read-only mode (e.g. a Task is currently running on the active tab):
          // NEVER navigate, click, mutate lastTabInfo, or emit sendHello for the history target.
          const targetConvId = chosen.id || extractConvIdFromUrl(chosen.url || '');
          let rpcHistory = null;
          if (targetConvId) {
            try {
              rpcHistory = await readConversationTurnsViaRpc(targetConvId, tab);
            } catch (e) { rpcHistory = null; }
          }
          if (rpcHistory && rpcHistory.ok) {
            wsSend({
              type: 'CONVERSATION_OPENED',
              requestId: msg.requestId || null,
              ok: true,
              readOnly: true,
              source: 'rpc',
              item: chosen,
              lastReply: rpcHistory.lastReply || '',
              lastReplyChars: rpcHistory.lastReplyChars || 0,
              lastUserPrompt: rpcHistory.lastUserPrompt || '',
              thoughtHeader: rpcHistory.thoughtHeader || '',
              responseCount: rpcHistory.responseCount || 0,
              userTurnCount: rpcHistory.userTurnCount || 0,
              generatedFilesInLastTurn: 0,
              lastTurnGeneratedFiles: [],
              hasImagesInLastTurn: 0,
              phase: rpcHistory.phase || 'completed'
            });
          } else if (chosen.url) {
            // RPC unavailable: inspect via isolated inactive temp tab so the running Task tab is untouched.
            const insp = await inspectConversationProgress({
              target: chosen.url,
              full: true,
              exact: true,
              openIfClosed: true
            });
            const prog = (insp && insp.progress) || null;
            wsSend({
              type: 'CONVERSATION_OPENED',
              requestId: msg.requestId || null,
              ok: !!(insp && insp.ok && prog),
              readOnly: true,
              source: (insp && insp.source) || 'dom_temp_tab',
              item: chosen,
              lastReply: (prog && prog.answerPreview) || '',
              lastReplyChars: (prog && prog.answerChars) || 0,
              lastUserPrompt: (prog && prog.lastUserPrompt) || '',
              thoughtHeader: (prog && prog.thoughtHeader) || '',
              responseCount: (prog && prog.responseCount) || 0,
              userTurnCount: (prog && prog.userTurnCount) || 0,
              generatedFilesInLastTurn: (prog && prog.generatedFilesInLastTurn) || 0,
              lastTurnGeneratedFiles: (prog && prog.lastTurnGeneratedFiles) || [],
              hasImagesInLastTurn: (prog && prog.hasImagesInLastTurn) || 0,
              phase: (prog && prog.phase) || '',
              error: (insp && insp.error) || (prog ? '' : 'Read-only history inspection failed.')
            });
          } else {
            wsSend({
              type: 'CONVERSATION_OPENED',
              requestId: msg.requestId || null,
              ok: false,
              readOnly: true,
              error: 'Cannot read history without a conversation URL while a Task is running.'
            });
          }
        } else if (chosen.url) {
          const targetConvId = chosen.id || extractConvIdFromUrl(chosen.url);
          const currentConvId = extractConvIdFromUrl(tab.url || '');
          let rpcHistory = null;
          try {
            rpcHistory = await readConversationTurnsViaRpc(targetConvId, tab);
          } catch (e) { rpcHistory = null; }

          if (!isSecondarySlotTab) {
            lastTabInfo.url = chosen.url;
            lastTabInfo.conversationId = targetConvId;
            lastTabInfo.conversationTitle = chosen.title || '';
            lastTabInfo.isNewChat = false;
          }

          if (!currentConvId || currentConvId !== targetConvId) {
            await chrome.tabs.update(tab.id, { url: chosen.url });
            await waitForTabComplete(tab.id, 15000, targetConvId);
          }

          if (rpcHistory && rpcHistory.ok) {
            if (!isSecondarySlotTab) {
              await sendHello({
                url: rpcHistory.url || chosen.url,
                conversationId: lastTabInfo.conversationId,
                conversationTitle: chosen.title || lastTabInfo.conversationTitle,
                isNewChat: false
              });
            }
            wsSend({
              type: 'CONVERSATION_OPENED',
              requestId: msg.requestId || null,
              ok: true,
              source: 'rpc',
              item: chosen,
              lastReply: rpcHistory.lastReply || '',
              lastReplyChars: rpcHistory.lastReplyChars || 0,
              lastUserPrompt: rpcHistory.lastUserPrompt || '',
              thoughtHeader: rpcHistory.thoughtHeader || '',
              responseCount: rpcHistory.responseCount || 0,
              userTurnCount: rpcHistory.userTurnCount || 0,
              generatedFilesInLastTurn: 0,
              lastTurnGeneratedFiles: [],
              hasImagesInLastTurn: 0,
              phase: rpcHistory.phase || 'completed'
            });
          } else {
            const prog = await waitForHydratedProgress(tab, {
              full: true,
              exact: true,
              expectedConvId: targetConvId,
              requireAnswer: true,
              timeoutMs: 14000
            });
            if (!isSecondarySlotTab) {
              await sendHello({
                url: (prog && prog.url) || chosen.url,
                conversationId: lastTabInfo.conversationId,
                conversationTitle: chosen.title || (prog && prog.title) || lastTabInfo.conversationTitle,
                isNewChat: false
              });
            }
            wsSend({
              type: 'CONVERSATION_OPENED',
              requestId: msg.requestId || null,
              ok: true,
              source: 'dom',
              item: chosen,
              lastReply: (prog && prog.answerPreview) || '',
              lastReplyChars: (prog && prog.answerChars) || 0,
              lastUserPrompt: (prog && prog.lastUserPrompt) || '',
              thoughtHeader: (prog && prog.thoughtHeader) || '',
              responseCount: (prog && prog.responseCount) || 0,
              userTurnCount: (prog && prog.userTurnCount) || 0,
              generatedFilesInLastTurn: (prog && prog.generatedFilesInLastTurn) || 0,
              lastTurnGeneratedFiles: (prog && prog.lastTurnGeneratedFiles) || [],
              hasImagesInLastTurn: (prog && prog.hasImagesInLastTurn) || 0,
              phase: (prog && prog.phase) || ''
            });
          }
        } else {
          const clickRes = await ensureContentScriptAndSend(tab, {
            type: 'BRIDGE_OPEN_CONVERSATION_CLICK',
            payload: { title: chosen.title }
          });
          const openedOk = !!(clickRes && clickRes.ok);
          const openedUrl = (clickRes && clickRes.url) || tab.url || '';
          const prevConvId = (clickRes && clickRes.previousConvId) || extractConvIdFromUrl(tab.url || '');
          const realChosenId = (chosen.id && !/^row_\d+$/.test(chosen.id)) ? chosen.id : '';
          const urlConvId = extractConvIdFromUrl(openedUrl);
          const targetConvId = realChosenId || (urlConvId && urlConvId !== prevConvId ? urlConvId : '');
          const excludeConvId = (!targetConvId && prevConvId && !chosen.active) ? prevConvId : '';
          const prog = openedOk
            ? await waitForHydratedProgress(tab, {
              full: true,
              exact: true,
              expectedConvId: targetConvId,
              excludeConvId: excludeConvId,
              requireAnswer: true,
              timeoutMs: 14000
            })
            : null;
          const finalOpenedUrl = (prog && prog.url) || openedUrl;
          if (openedOk && !isSecondarySlotTab) {
            lastTabInfo.url = finalOpenedUrl;
            lastTabInfo.conversationId = targetConvId || (prog && prog.conversationId) || '';
            lastTabInfo.conversationTitle = chosen.title || (prog && prog.title) || '';
            lastTabInfo.isNewChat = false;
            await sendHello({
              url: lastTabInfo.url,
              conversationId: lastTabInfo.conversationId,
              conversationTitle: lastTabInfo.conversationTitle,
              isNewChat: false
            });
          }
          wsSend({
            type: 'CONVERSATION_OPENED',
            requestId: msg.requestId || null,
            ok: openedOk,
            item: Object.assign({}, chosen, { url: openedOk ? finalOpenedUrl : '' }),
            lastReply: (prog && prog.answerPreview) || '',
            lastReplyChars: (prog && prog.answerChars) || 0,
            lastUserPrompt: (prog && prog.lastUserPrompt) || '',
            thoughtHeader: (prog && prog.thoughtHeader) || '',
            responseCount: (prog && prog.responseCount) || 0,
            userTurnCount: (prog && prog.userTurnCount) || 0,
            generatedFilesInLastTurn: (prog && prog.generatedFilesInLastTurn) || 0,
            lastTurnGeneratedFiles: (prog && prog.lastTurnGeneratedFiles) || [],
            hasImagesInLastTurn: (prog && prog.hasImagesInLastTurn) || 0,
            phase: (prog && prog.phase) || '',
            error: (clickRes && clickRes.error) || ''
          });
        }
      } else if (type === 'STOP_TURN' || type === 'CANCEL_TURN') {
        const resp = await ensureContentScriptAndSend(tab, {
          type: 'BRIDGE_STOP_TURN',
          turnId: msg.turnId || null
        });
        if (type === 'STOP_TURN' || msg.requestId) {
          wsSend({
            type: 'STOP_TURN_RESULT',
            requestId: msg.requestId || null,
            ok: !!(resp && resp.ok),
            clickedStop: !!(resp && resp.clickedStop)
          });
        }
      } else if (type === 'LIST_GENERATED_FILES') {
        // Default to including collapsed turns: Gemini hides earlier answers
        // behind display:none, and their artifacts are still downloadable.
        const includeCollapsed = msg.includeCollapsed === undefined ? true : !!msg.includeCollapsed;
        const resp = await ensureContentScriptAndSend(tab, {
          type: 'BRIDGE_LIST_GENERATED_FILES',
          payload: { includeCollapsed: includeCollapsed }
        });
        wsSend({
          type: 'GENERATED_FILES_LIST',
          requestId: msg.requestId || null,
          ok: !!(resp && resp.ok),
          files: (resp && resp.files) || [],
          error: (resp && resp.error) || ''
        });
      } else if (type === 'DOWNLOAD_GENERATED_FILES') {
        const resolved = await ensureContentScriptAndSend(tab, {
          type: 'BRIDGE_RESOLVE_GENERATED_FILES',
          payload: {
            selector: msg.selector || { mode: 'latest' },
            includeCollapsed: msg.includeCollapsed === undefined ? true : !!msg.includeCollapsed
          }
        });
        const targets = (resolved && resolved.files) || [];
        if (!targets.length) {
          wsSend({
            type: 'DOWNLOAD_FILES_RESULT',
            requestId: msg.requestId || null,
            ok: false,
            files: [],
            matchedCount: 0,
            errors: [],
            error: (resolved && resolved.error) || 'No matching generated files found in the current Gemini conversation.'
          });
          return;
        }
        const captured = await captureGeneratedFilesInTab(tab.id, targets);
        wsSend({
          type: 'DOWNLOAD_FILES_RESULT',
          requestId: msg.requestId || null,
          ok: captured.files.length > 0,
          files: captured.files,
          matchedCount: targets.length,
          errors: captured.errors,
          error: captured.files.length ? '' : (captured.errors[0] || 'Failed to download matched file(s).')
        });
      } else if (type === 'INSPECT_DOM') {
        const resp = await ensureContentScriptAndSend(tab, {
          type: 'BRIDGE_INSPECT_DOM',
          payload: msg
        });
        wsSend({
          type: 'DOM_INSPECT_RESULT',
          requestId: msg.requestId || null,
          data: resp || {}
        });
      } else if (msg.requestId) {
        wsSend({
          type: 'COMMAND_ERROR',
          requestId: msg.requestId,
          error: 'Unsupported bridge command: ' + type
        });
      }
    } catch (err) {
      warn('Command dispatch error:', type, err);
      if (msg.turnId) {
        wsSend({
          type: 'TURN_ERROR',
          turnId: msg.turnId,
          code: 'dispatch_error',
          error: String(err && err.message || err)
        });
      } else if (msg.requestId) {
        wsSend({
          type: 'COMMAND_ERROR',
          requestId: msg.requestId,
          error: String(err && err.message || err)
        });
      }
    }
  }

  function enqueueTurnEvent(ev) {
    if (!ev || !ev.type || !TURN_EVENT_TYPES[ev.type]) return;
    if (pendingTurnEvents.length >= MAX_PENDING_EVENTS) {
      // Drop the oldest non-terminal delta first so TURN_DONE/TURN_ERROR/OUTPUT_* are never lost
      const dropIdx = pendingTurnEvents.findIndex(function (item) {
        return item && (item.type === 'STREAM_DELTA' || item.type === 'THOUGHT_DELTA' || item.type === 'TURN_STAGE');
      });
      if (dropIdx !== -1) pendingTurnEvents.splice(dropIdx, 1);
      else pendingTurnEvents.shift();
    }
    pendingTurnEvents.push(ev);
  }

  function flushPendingTurnEvents() {
    while (pendingTurnEvents.length && ws && ws.readyState === WebSocket.OPEN) {
      const next = pendingTurnEvents[0];
      if (!wsSend(next)) break;
      pendingTurnEvents.shift();
    }
  }

  function clearConnectWatchdog() {
    if (connectWatchdog) {
      clearTimeout(connectWatchdog);
      connectWatchdog = 0;
    }
  }

  function stopHeartbeat() {
    if (heartbeatTimer) {
      clearInterval(heartbeatTimer);
      heartbeatTimer = 0;
    }
  }

  function checkHeartbeatHealth(nowMs) {
    const now = typeof nowMs === 'number' ? nowMs : Date.now();
    if (!ws || ws.readyState !== WebSocket.OPEN) return false;
    if (lastPongAt && (now - lastPongAt > HEARTBEAT_TIMEOUT_MS)) {
      warn('WebSocket heartbeat timed out (no PONG for ' + (now - lastPongAt) + 'ms); forcing reconnect');
      try { ws.close(); } catch (e) { /* ignore */ }
      return false;
    }
    wsSend({ type: 'PING', ts: now });
    return true;
  }

  function startHeartbeat() {
    stopHeartbeat();
    heartbeatTimer = setInterval(function () {
      checkHeartbeatHealth();
    }, HEARTBEAT_MS);
  }

  function persistSingleAccountBlock(reason) {
    singleAccountBlocked = reason || 'blocked';
    try {
      if (chrome.storage && chrome.storage.session && chrome.storage.session.set) {
        chrome.storage.session.set({ [SINGLE_ACCOUNT_BLOCK_KEY]: singleAccountBlocked });
      }
    } catch (e) { /* session storage is optional; the in-memory flag still covers this lifetime */ }
  }

  function loadSingleAccountBlock() {
    try {
      if (!(chrome.storage && chrome.storage.session && chrome.storage.session.get)) {
        return Promise.resolve(singleAccountBlocked);
      }
      return chrome.storage.session.get([SINGLE_ACCOUNT_BLOCK_KEY]).then(function (res) {
        const saved = res && res[SINGLE_ACCOUNT_BLOCK_KEY];
        if (saved) singleAccountBlocked = String(saved);
        return singleAccountBlocked;
      }).catch(function () { return singleAccountBlocked; });
    } catch (e) {
      return Promise.resolve(singleAccountBlocked);
    }
  }

  function setSingleAccountBlocked(reason) {
    persistSingleAccountBlock(reason);
    stopHeartbeat();
    const sock = ws;
    ws = null;
    try {
      if (sock) sock.close();
    } catch (e) { /* ignore */ }
  }

  function scheduleReconnect() {
    if (singleAccountBlocked) return;
    if (reconnectTimer) return;
    const delay = backoffMs;
    backoffMs = Math.min(MAX_BACKOFF_MS, Math.round(backoffMs * 1.8));
    reconnectTimer = setTimeout(function () {
      reconnectTimer = 0;
      connect();
    }, delay);
  }

  async function connect() {
    await loadSingleAccountBlock();
    if (singleAccountBlocked) return;
    if (connecting) return;
    if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) return;

    connecting = true;
    let cfg;
    try {
      cfg = await loadBridgeSettings();
    } catch (e) {
      connecting = false;
      scheduleReconnect();
      return;
    }
    if (!cfg.token) {
      connecting = false;
      // Token not provisioned yet; retry slowly
      scheduleReconnect();
      return;
    }

    const sep = cfg.wsUrl.indexOf('?') === -1 ? '?' : '&';
    const url = cfg.wsUrl + sep + 'token=' + encodeURIComponent(cfg.token) + '&profileId=' + encodeURIComponent(cfg.profileId || 'default');

    try {
      const sock = new WebSocket(url);
      ws = sock;
      clearConnectWatchdog();
      connectWatchdog = setTimeout(function () {
        connectWatchdog = 0;
        if (ws === sock && sock.readyState === WebSocket.CONNECTING) {
          warn('WebSocket connect timed out after ' + CONNECT_TIMEOUT_MS + 'ms; retrying');
          connecting = false;
          try { sock.close(); } catch (e) { /* ignore */ }
          if (ws === sock) ws = null;
          scheduleReconnect();
        }
      }, CONNECT_TIMEOUT_MS);

      sock.onopen = function () {
        if (ws !== sock) return;
        clearConnectWatchdog();
        connecting = false;
        wsConnected = true;
        lastPongAt = Date.now();
        backoffMs = MIN_BACKOFF_MS;
        log('Connected to local bridge:', cfg.wsUrl, 'profile=', cfg.profileId);
        startHeartbeat();
        Promise.resolve(sendHello()).finally(function () {
          flushPendingTurnEvents();
        });
      };

      sock.onmessage = function (evt) {
        if (ws !== sock) return;
        lastPongAt = Date.now();
        let msg = null;
        try {
          msg = JSON.parse(evt.data);
        } catch (e) {
          return;
        }
        handleBridgeCommand(msg);
      };

      sock.onerror = function () {
        if (ws !== sock) return;
        clearConnectWatchdog();
        connecting = false;
      };

      sock.onclose = function (ev) {
        if (ws !== sock) return;
        clearConnectWatchdog();
        connecting = false;
        wsConnected = false;
        stopHeartbeat();
        if (ws === sock) ws = null;
        // 4003 = unknown profileId, 4004 = evicted because another account connected.
        // Both mean "this browser is not the active account any more". Reconnecting would fight
        // the other window for the connection forever, so stay disconnected until the next launch
        // rewrites bridge-bootstrap.js (which triggers a reload) or the user reloads the extension.
        const code = ev && ev.code;
        if (code === 4004) {
          warn('Another account connected; this window is no longer the active account. Staying disconnected.');
          setSingleAccountBlocked('evicted');
          return;
        }
        if (code === 4003) {
          warn('Bridge rejected this profileId; stopping reconnect until the extension is reloaded.');
          setSingleAccountBlocked('unknown-profile');
          return;
        }
        scheduleReconnect();
      };
    } catch (e) {
      clearConnectWatchdog();
      connecting = false;
      warn('WebSocket init error', e);
      scheduleReconnect();
    }
  }

  // Keepalive alarm ensures SW wakes up and reconnects if browser ever suspends it
  function ensureKeepaliveAlarm() {
    try {
      chrome.alarms.create(KEEPALIVE_ALARM, { periodInMinutes: 0.5 });
    } catch (e) { /* ignore */ }
  }

  chrome.alarms.onAlarm.addListener(function (alarm) {
    if (alarm && alarm.name === KEEPALIVE_ALARM) {
      if (!checkHeartbeatHealth()) connect();
    }
  });

  // Relay messages from content script (bridge-dom.js) to local bridge WS
  chrome.runtime.onMessage.addListener(function (msg, sender, sendResponse) {
    if (!msg || typeof msg !== 'object') return;

    if (msg.type === 'BRIDGE_EVENT' && msg.event) {
      const ev = msg.event;
      const senderTabId = (sender && sender.tab) ? sender.tab.id : null;
      const isSecondarySender = !!(senderTabId && slotTabIds.has(senderTabId));
      if (sender && sender.tab && !isSecondarySender) {
        lastTabInfo.tabId = sender.tab.id;
        if (sender.tab.url) lastTabInfo.url = sender.tab.url;
      }
      if (ev.type === 'TAB_READY') {
        if (!isSecondarySender) {
          if (ev.activeModel) lastTabInfo.activeModel = ev.activeModel;
          if (ev.conversationId !== undefined) lastTabInfo.conversationId = String(ev.conversationId || '');
          if (ev.conversationTitle) lastTabInfo.conversationTitle = String(ev.conversationTitle);
          if (typeof ev.isNewChat === 'boolean') lastTabInfo.isNewChat = ev.isNewChat;
          if (Array.isArray(ev.availableModels) && ev.availableModels.length) {
            lastTabInfo.availableModels = ev.availableModels;
          }
          sendHello();
        }
      } else {
        if (ev.type === 'TURN_DONE' && !isSecondarySender) {
          if (ev.url) lastTabInfo.url = String(ev.url);
          if (ev.conversationId !== undefined) lastTabInfo.conversationId = String(ev.conversationId || '');
          if (ev.conversationTitle && (!isGenericConvTitle(ev.conversationTitle) || !lastTabInfo.conversationTitle || isGenericConvTitle(lastTabInfo.conversationTitle))) {
            lastTabInfo.conversationTitle = String(ev.conversationTitle);
          }
          if (typeof ev.isNewChat === 'boolean') lastTabInfo.isNewChat = ev.isNewChat;
        }
        if (!wsSend(ev)) {
          enqueueTurnEvent(ev);
          if (!connecting && (!ws || ws.readyState !== WebSocket.OPEN)) {
            connect();
          }
        }
      }
      sendResponse({ ok: true, connected: wsConnected });
      return true;
    }

    if (msg.type === 'BRIDGE_FETCH_IMAGE' && msg.url) {
      if (
        (chrome.runtime && chrome.runtime.id && sender && sender.id && sender.id !== chrome.runtime.id) ||
        !(sender && sender.tab && isGeminiAppUrl(sender.tab.url))
      ) {
        sendResponse({ ok: false, error: 'Unauthorized sender for BRIDGE_FETCH_IMAGE' });
        return false;
      }
      fetchImageAsBase64(msg.url)
        .then(function (data) {
          sendResponse({ ok: true, data: data });
        })
        .catch(function (err) {
          sendResponse({ ok: false, error: String(err && err.message || err) });
        });
      return true;
    }

    if (msg.type === 'BRIDGE_CAPTURE_GENERATED_FILES' && Array.isArray(msg.targets)) {
      const tabId = (sender && sender.tab && sender.tab.id) || lastTabInfo.tabId;
      if (!tabId) {
        sendResponse({ ok: false, count: 0, error: 'Missing tabId' });
        return false;
      }
      captureGeneratedFilesInTab(tabId, msg.targets)
        .then(function (res) {
          if (res.files && res.files.length) {
            const ev = {
              type: 'OUTPUT_FILES',
              turnId: msg.turnId || null,
              files: res.files,
              errors: res.errors || []
            };
            if (!wsSend(ev)) enqueueTurnEvent(ev);
          }
          sendResponse({ ok: true, count: (res.files && res.files.length) || 0, errors: res.errors || [] });
        })
        .catch(function (err) {
          sendResponse({ ok: false, count: 0, error: String(err && err.message || err) });
        });
      return true;
    }

    if (msg.type === 'AA_EVENT' && msg.event === 'click') {
      // Push updated Always Allow click stats asynchronously
      setTimeout(function () {
        if (wsConnected) sendHello();
      }, 250);
    }
  });

  chrome.tabs.onUpdated.addListener(function (tabId, changeInfo, tab) {
    if (tempInspectTabIds.has(tabId) || slotTabIds.has(tabId)) return;
    const isTargetTab = !lastTabInfo.tabId || tabId === lastTabInfo.tabId;
    if (isTargetTab && (changeInfo.status === 'complete' || changeInfo.url) && tab && isGeminiAppUrl(tab.url)) {
      lastTabInfo.tabId = tabId;
      lastTabInfo.url = tab.url;
      if (wsConnected) {
        if (urlSyncTimer) clearTimeout(urlSyncTimer);
        urlSyncTimer = setTimeout(function () {
          urlSyncTimer = 0;
          sendHello();
        }, 700);
      }
    }
  });

  async function dedupeBlankGeminiTabs() {
    try {
      const tabs = await chrome.tabs.query({
        url: ['https://gemini.google.com/*']
      });
      const blankAppTabs = (tabs || []).filter(function (t) {
        return !slotTabIds.has(t.id) && /^https:\/\/gemini\.google\.com(?:\/u\/\d+)?\/app\/?(?:[?#]|$)/i.test(t.url || '');
      });
      if (blankAppTabs.length > 1) {
        // Keep the first (or active) /app tab, close extra duplicate blank /app tabs.
        // Dedicated slot windows are deliberately excluded.
        const keep = blankAppTabs.find(function (t) { return t.active; }) || blankAppTabs[0];
        for (const t of blankAppTabs) {
          if (t.id !== keep.id) {
            try { await chrome.tabs.remove(t.id); } catch (e) {}
          }
        }
      }
    } catch (e) { /* ignore */ }
  }

  chrome.runtime.onStartup.addListener(function () {
    ensureKeepaliveAlarm();
    connect();
    setTimeout(dedupeBlankGeminiTabs, 2500);
  });

  chrome.runtime.onInstalled.addListener(function () {
    ensureKeepaliveAlarm();
    connect();
  });

  // Immediate cold-start connect
  ensureKeepaliveAlarm();
  connect();

  if (chrome.tabs && chrome.tabs.onRemoved && typeof chrome.tabs.onRemoved.addListener === 'function') {
    chrome.tabs.onRemoved.addListener(function (tabId) {
      unregisterSlotTab(tabId);
      tempInspectTabIds.delete(tabId);
      if (lastTabInfo.tabId && tabId === lastTabInfo.tabId) {
        lastTabInfo.tabId = null;
        lastTabInfo.url = '';
        lastTabInfo.conversationId = '';
        lastTabInfo.conversationTitle = 'New Chat';
        if (wsConnected) sendHello();
      }
    });
  }

  // Off-screen taskbar-click rescue:
  // If a dedicated browser window was parked off-screen (e.g. -2400,-2400 or -32000,-32000)
  // and later becomes visible on the taskbar, clicking its taskbar button focuses the window
  // without moving it back onto the monitor. Detect that focus event after the initial startup
  // grace window and pull the window back into a safe on-screen position.
  const OFFSCREEN_DUAL_AXIS_THRESHOLD = -2000;
  const OFFSCREEN_EXTREME_AXIS_THRESHOLD = -10000;
  const STARTUP_FOCUS_RESCUE_GRACE_MS = 5000;
  const FOCUS_RESCUE_COOLDOWN_MS = 1500;
  const RESCUE_WINDOW_LEFT = 120;
  const RESCUE_WINDOW_TOP = 60;
  const RESCUE_WINDOW_WIDTH = 1280;
  const RESCUE_WINDOW_HEIGHT = 900;
  const FOCUS_RESCUE_BOOT_KEY = 'gwbFocusRescueBootMs';
  const workerBootMs = Date.now();
  let sessionBootMsPromise = null;
  const lastFocusRescueByWin = new Map();
  const rescuingWindowIds = new Set();

  function getSessionBootMs() {
    if (!sessionBootMsPromise) {
      sessionBootMsPromise = (async function () {
        try {
          if (chrome.storage && chrome.storage.session && typeof chrome.storage.session.get === 'function') {
            const stored = await chrome.storage.session.get(FOCUS_RESCUE_BOOT_KEY);
            const saved = stored && Number(stored[FOCUS_RESCUE_BOOT_KEY]);
            if (Number.isFinite(saved) && saved > 0) {
              return saved;
            }
            if (typeof chrome.storage.session.set === 'function') {
              await chrome.storage.session.set({ [FOCUS_RESCUE_BOOT_KEY]: workerBootMs });
            }
          }
        } catch (e) { /* fall back to in-memory workerBootMs */ }
        return workerBootMs;
      })();
    }
    return sessionBootMsPromise;
  }
  // Eagerly seed the session boot timestamp once per browser session (survives MV3 worker sleep/wake).
  getSessionBootMs();

  function isWindowBoundsOffScreen(win) {
    if (!win || typeof win !== 'object') return false;
    const left = Number(win.left);
    const top = Number(win.top);
    if (!Number.isFinite(left) || !Number.isFinite(top)) return false;
    if (left <= OFFSCREEN_EXTREME_AXIS_THRESHOLD || top <= OFFSCREEN_EXTREME_AXIS_THRESHOLD) {
      return true;
    }
    return left <= OFFSCREEN_DUAL_AXIS_THRESHOLD && top <= OFFSCREEN_DUAL_AXIS_THRESHOLD;
  }

  async function rescueOffScreenFocusedWindow(windowId, nowOverride) {
    const noneId = (chrome.windows && typeof chrome.windows.WINDOW_ID_NONE === 'number')
      ? chrome.windows.WINDOW_ID_NONE
      : -1;
    if (typeof windowId !== 'number' || !Number.isFinite(windowId) || windowId < 0 || windowId === noneId) {
      return { rescued: false, reason: 'invalid_window_id' };
    }
    const now = (typeof nowOverride === 'number' && Number.isFinite(nowOverride)) ? nowOverride : Date.now();
    const bootMs = await getSessionBootMs();
    if (now - bootMs < STARTUP_FOCUS_RESCUE_GRACE_MS) {
      return { rescued: false, reason: 'startup_grace' };
    }
    const prevTs = lastFocusRescueByWin.get(windowId) || 0;
    if (now - prevTs < FOCUS_RESCUE_COOLDOWN_MS) {
      return { rescued: false, reason: 'cooldown' };
    }
    if (rescuingWindowIds.has(windowId)) {
      return { rescued: false, reason: 'in_flight' };
    }
    if (!chrome.windows || typeof chrome.windows.get !== 'function' || typeof chrome.windows.update !== 'function') {
      return { rescued: false, reason: 'api_unavailable' };
    }
    rescuingWindowIds.add(windowId);
    try {
      const win = await chrome.windows.get(windowId);
      if (!win || (win.type && win.type !== 'normal')) {
        return { rescued: false, reason: 'non_normal_window' };
      }
      if (!isWindowBoundsOffScreen(win)) {
        return { rescued: false, reason: 'on_screen' };
      }
      const updateInfo = {
        state: 'normal',
        left: RESCUE_WINDOW_LEFT,
        top: RESCUE_WINDOW_TOP,
        focused: true
      };
      if (!Number.isFinite(Number(win.width)) || Number(win.width) < 400) {
        updateInfo.width = RESCUE_WINDOW_WIDTH;
      }
      if (!Number.isFinite(Number(win.height)) || Number(win.height) < 300) {
        updateInfo.height = RESCUE_WINDOW_HEIGHT;
      }
      await chrome.windows.update(windowId, updateInfo);
      lastFocusRescueByWin.set(windowId, now);
      return { rescued: true, reason: 'moved_on_screen', updateInfo: updateInfo };
    } catch (e) {
      return { rescued: false, reason: 'error', error: String((e && e.message) || e || '') };
    } finally {
      rescuingWindowIds.delete(windowId);
    }
  }

  if (chrome.windows && chrome.windows.onFocusChanged && typeof chrome.windows.onFocusChanged.addListener === 'function') {
    chrome.windows.onFocusChanged.addListener(function (windowId) {
      rescueOffScreenFocusedWindow(windowId);
    });
  }

  if (chrome.windows && chrome.windows.onRemoved && typeof chrome.windows.onRemoved.addListener === 'function') {
    chrome.windows.onRemoved.addListener(function (windowId) {
      lastFocusRescueByWin.delete(windowId);
      rescuingWindowIds.delete(windowId);
    });
  }

  root.GeminiBridgeWS = {
    connect: connect,
    sendHello: sendHello,
    isConnected: function () { return wsConnected; },
    checkHeartbeatHealth: checkHeartbeatHealth,
    getPendingEventCount: function () { return pendingTurnEvents.length; },
    isWindowBoundsOffScreen: isWindowBoundsOffScreen,
    rescueOffScreenFocusedWindow: rescueOffScreenFocusedWindow
  };
})(typeof globalThis !== 'undefined' ? globalThis : self);

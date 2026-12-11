/*
 * Always Allow 自动确认 —— 执行引擎
 * -------------------------------------------------------------
 * 职责：
 *   1. 判断当前页面是否命中规则
 *   2. 用 MutationObserver + 自适应轮询感知"弹窗延迟出现"
 *   3. 去重、节流、悬停让路，然后真实点击
 *   4. 点击后校验卡片是否消失，必要时有限次重试
 *   5. 记录事件并上报后台（角标 / 统计）
 *
 * 依赖：globalThis.AACore（定位与安全判定）、globalThis.AAConfig（仅类型参考）
 * 暴露：globalThis.AAEngine
 */
(function (root) {
  'use strict';

  const Core = root.AACore;
  const Config = root.AAConfig;

  const state = {
    config: null,
    rule: null,
    active: false,
    runId: 0,
    lastHref: '',

    observer: null,
    initTimer: 0,
    debounceTimer: 0,
    pendingSince: 0,
    pollTimer: 0,
    verifyTimer: 0,
    retryTimer: 0,
    fastUntil: 0,
    lastScanAt: 0,
    busy: false,

    clicked: null,          // WeakSet：同一 DOM 节点只点一次
    attempts: null,         // WeakMap：点击尝试次数
    clickTimes: [],         // 最近点击时间戳（分钟级限流）
    cardClicks: new Map(),  // 卡片指纹 -> { count, first }

    stats: { clicks: 0, blocked: 0, scans: 0, since: 0 },
    events: [],
    lastEvent: null,
    lastPointer: { x: -1, y: -1, t: 0 },

    startedAt: 0,
    listenersBound: false
  };

  /* ------------------------------------------------------------------ 工具 */

  function cfg() {
    return state.config || { timing: {}, safety: {} };
  }

  function t() {
    return cfg().timing || {};
  }

  function s() {
    return cfg().safety || {};
  }

  function log() {
    if (!cfg().debug) return;
    const args = Array.prototype.slice.call(arguments);
    args.unshift('%c[AlwaysAllow]', 'color:#1a73e8;font-weight:600');
    console.log.apply(console, args);
  }

  function record(kind, detail) {
    const evt = {
      ts: Date.now(),
      kind: kind,
      detail: detail || null,
      url: location.href,
      rule: state.rule ? state.rule.id : null
    };
    state.lastEvent = evt;
    state.events.push(evt);
    if (state.events.length > 60) state.events.shift();
    if (kind === 'click' && cfg().debug) log('点击', detail);
  }

  function notifyBackground(payload) {
    try {
      const p = chrome.runtime.sendMessage(payload);
      if (p && typeof p.catch === 'function') p.catch(function () {});
    } catch (e) { /* 扩展上下文失效时静默 */ }
  }

  /* ------------------------------------------------------------ 生命周期 */

  function init(config) {
    stop();
    if (!config) return;
    state.config = config;
    state.lastHref = location.href;

    if (Config && typeof Config.isHttpUrl === 'function' && !Config.isHttpUrl(location.href)) {
      state.rule = null;
      state.active = false;
      log('非 http(s) 页面，已跳过', location.href);
      return;
    }

    if (!config.enabled) {
      state.rule = null;
      state.active = false;
      log('总开关关闭');
      return;
    }

    // 即使当前路径暂未命中规则，也要先绑定路由监听，确保 SPA 跳入目标路径时能激活
    bindListeners();

    const rule = (config.rules || []).find(function (r) {
      return r && r.enabled !== false && Core.matchesUrl(location.href, r.urlPatterns);
    });

    state.rule = rule || null;
    state.active = !!rule;
    if (!state.active) {
      log('当前页面未命中任何规则', location.href);
      return;
    }

    const myRunId = state.runId;
    state.clicked = new WeakSet();
    state.attempts = new WeakMap();
    state.clickTimes = [];
    state.cardClicks.clear();
    state.stats.since = Date.now();
    state.startedAt = Date.now();
    state.fastUntil = Date.now() + (t().fastPollWindowMs || 20000);

    startObserver(myRunId);
    startPolling(myRunId);

    const delay = Math.max(0, t().initialDelayMs || 150);
    state.initTimer = setTimeout(function () {
      state.initTimer = 0;
      if (myRunId !== state.runId || !state.active) return;
      scan('init');
    }, delay);

    log('已启用：' + rule.name + ' @ ' + location.href);
  }

  function stop() {
    state.runId++;
    if (state.observer) {
      state.observer.disconnect();
      state.observer = null;
    }
    if (state.initTimer) {
      clearTimeout(state.initTimer);
      state.initTimer = 0;
    }
    if (state.debounceTimer) {
      clearTimeout(state.debounceTimer);
      state.debounceTimer = 0;
    }
    if (state.pollTimer) {
      clearTimeout(state.pollTimer);
      state.pollTimer = 0;
    }
    if (state.verifyTimer) {
      clearTimeout(state.verifyTimer);
      state.verifyTimer = 0;
    }
    if (state.retryTimer) {
      clearTimeout(state.retryTimer);
      state.retryTimer = 0;
    }
    state.pendingSince = 0;
    state.active = false;
    state.busy = false;
  }

  function handleRouteChange() {
    if (location.href === state.lastHref) return;
    state.lastHref = location.href;
    if (!state.config) return;
    log('检测到 SPA 路由变化，重新匹配规则', location.href);
    init(state.config);
  }

  function bindListeners() {
    if (state.listenersBound) return;
    const doc = root.document;

    try {
      // 跟踪指针位置：用户正把鼠标放在按钮上时让路
      if (doc && typeof doc.addEventListener === 'function') {
        doc.addEventListener('pointermove', function (e) {
          state.lastPointer.x = e.clientX;
          state.lastPointer.y = e.clientY;
          state.lastPointer.t = Date.now();
        }, { passive: true, capture: true });

        doc.addEventListener('visibilitychange', function () {
          if (!doc.hidden) schedule(200);
        });
      }

      if (typeof root.addEventListener === 'function') {
        root.addEventListener('pagehide', function () {
          // 刷新 / 跳转前不做清理，让浏览器回收；仅重置忙标志，避免 bfcache 恢复后卡死
          state.busy = false;
        });

        root.addEventListener('pageshow', function (e) {
          if (e.persisted) {
            state.busy = false;
            schedule(300);
          }
        });

        root.addEventListener('popstate', handleRouteChange);
        root.addEventListener('hashchange', handleRouteChange);
      }

      // Chrome 102+ 原生 Navigation API，覆盖 SPA pushState/replaceState 路由跳转
      if (root.navigation && typeof root.navigation.addEventListener === 'function') {
        root.navigation.addEventListener('navigatesuccess', handleRouteChange);
      }
    } catch (e) {
      log('事件绑定异常（不影响主流程）', e);
    }

    state.listenersBound = true;
  }

  /* -------------------------------------------------------------- 观察器 */

  function startObserver(myRunId) {
    if (state.observer || !root.document.documentElement) return;
    state.observer = new MutationObserver(function (mutations) {
      if (myRunId !== state.runId || !state.active) return;
      for (let i = 0; i < mutations.length; i++) {
        const m = mutations[i];
        if (m.type === 'childList' && (m.addedNodes.length || m.removedNodes.length)) {
          schedule();
          return;
        }
        if (m.type === 'attributes') {
          schedule();
          return;
        }
      }
    });
    state.observer.observe(root.document.documentElement, {
      childList: true,
      subtree: true,
      attributes: true,
      attributeFilter: ['disabled', 'aria-disabled', 'hidden', 'aria-expanded', 'class']
    });
  }

  /**
   * 防抖调度，但带"最大等待时间"：
   * Gemini 流式输出时 DOM 持续变化，纯防抖会被无限重置、永远不触发扫描，
   * 因此超过 maxWait(500ms) 就强制立刻扫一次。
   */
  function schedule(delay) {
    if (!state.active) return;
    const myRunId = state.runId;
    const wait = typeof delay === 'number' ? delay : (t().mutationDebounceMs || 120);
    const MAX_WAIT = 500;
    const now = Date.now();
    if (!state.pendingSince) state.pendingSince = now;
    const waited = now - state.pendingSince;

    if (state.debounceTimer) {
      clearTimeout(state.debounceTimer);
      state.debounceTimer = 0;
    }

    // 后台标签页模式下，Chrome 会把 setTimeout 节流到 1s~60s；
    // MutationObserver 触发时直接用微任务立刻扫描，绕过定时器节流实现毫秒级后台响应。
    const doc = root.document;
    if (doc && doc.hidden && !s().onlyWhenVisible && typeof delay !== 'number') {
      if (now - state.lastScanAt >= (t().minScanIntervalMs || 150)) {
        state.pendingSince = 0;
        Promise.resolve().then(function () {
          if (myRunId !== state.runId || !state.active) return;
          scan('mutation-bg');
        });
        return;
      }
    }

    if (waited >= MAX_WAIT) {
      state.pendingSince = 0;
      scan('mutation-flush');
      return;
    }

    const next = Math.max(0, Math.min(wait, MAX_WAIT - waited));
    state.debounceTimer = setTimeout(function () {
      state.debounceTimer = 0;
      state.pendingSince = 0;
      if (myRunId !== state.runId || !state.active) return;
      scan('mutation');
    }, next);
  }

  /** 自适应节拍：页面刚打开时 400ms 快扫，之后降到 1.5s 心跳 */
  function startPolling(myRunId) {
    if (state.pollTimer) clearTimeout(state.pollTimer);
    const tick = function () {
      if (myRunId !== state.runId || !state.active) return;
      scan('poll');
      if (myRunId !== state.runId || !state.active) return;
      const fast = Date.now() < state.fastUntil;
      const next = fast ? (t().fastPollMs || 400) : (t().idlePollMs || 1500);
      state.pollTimer = setTimeout(tick, next);
    };
    state.pollTimer = setTimeout(tick, 300);
  }

  /* ------------------------------------------------------------------ 扫描 */

  function scan(reason) {
    if (!state.active || state.busy) return;
    const doc = root.document;
    if (!doc || !doc.documentElement) return;
    if (s().onlyWhenVisible && doc.hidden) return;

    const now = Date.now();
    if (now - state.lastScanAt < (t().minScanIntervalMs || 150)) return;
    state.lastScanAt = now;
    state.stats.scans++;

    try {
      // 折叠卡片先展开
      const expanded = Core.expandIfCollapsed(doc, state.rule, s());
      if (expanded) {
        log('展开折叠卡片 x' + expanded);
        schedule(250);
        return;
      }

      const result = Core.findTarget(doc, state.rule, s());
      if (!result.target) {
        if (cfg().debug && result.rejected.length) {
          log('无可用目标', reason, result.rejected.slice(0, 3).map(function (r) {
            return r.path + ' → ' + r.reason;
          }));
        }
        return;
      }
      handleTarget(result);
    } catch (err) {
      log('扫描异常', err);
    }
  }

  /* ------------------------------------------------------------ 点击流程 */

  function handleTarget(result) {
    const el = result.target;

    // 1) 同一节点只点一次
    if (state.clicked && state.clicked.has(el)) return;

    // 2) 用户正在按钮附近操作时让路
    if (s().skipIfUserHovering !== false && isUserHovering(el)) {
      record('skip-hover');
      return;
    }

    // 3) 每分钟 / 间隔限流
    if (!passRateLimit()) {
      record('rate-limited');
      log('触发限流，跳过本次点击');
      return;
    }

    // 4) 同一张卡片（同文案指纹）在窗口内的点击上限，防死循环
    const fp = result.fingerprint || Core.fingerprint(result.cardText, result.text);
    const win = t().cardWindowMs || 60000;
    const cap = t().maxClicksPerCard || 10;
    const now = Date.now();
    if (state.cardClicks.size > 100) {
      state.cardClicks.forEach(function (v, k) {
        if (now - v.first > win) state.cardClicks.delete(k);
      });
    }
    let rec = state.cardClicks.get(fp);
    if (!rec || now - rec.first > win) {
      rec = { count: 0, first: now };
      state.cardClicks.set(fp, rec);
    }
    if (rec.count >= cap) {
      record('card-limit', { fingerprint: fp, count: rec.count });
      log('该卡片点击次数已达上限，转为手动处理', fp);
      return;
    }
    rec.count++;

    // 5) 落地：滚动 → 高亮 → 点击 → 校验
    state.clicked.add(el);
    state.busy = true;
    doClick(el, result, 1, fp, state.runId);
  }

  function doClick(el, result, attempt, fp, myRunId) {
    if (myRunId !== state.runId || !state.active) return;
    if (!el.isConnected) {
      state.busy = false;
      return;
    }

    try {
      try {
        el.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
      } catch (e) {
        try { el.scrollIntoView({ block: 'center' }); } catch (e2) { /* ignore */ }
      }

      if (s().debugHighlight !== false) highlight(el);

      if (cfg().dryRun) {
        record('dry-run', { text: result.text, strategy: result.strategy && result.strategy.id, attempt: attempt });
        log('[试运行] 本应点击：' + result.text);
        state.busy = false;
        return;
      }

      dispatchClick(el);
    } catch (err) {
      log('点击异常', err);
      state.busy = false;
      return;
    }

    state.stats.clicks++;
    state.clickTimes.push(Date.now());
    record('click', {
      text: result.text,
      strategy: result.strategy && result.strategy.id,
      fingerprint: fp,
      attempt: attempt,
      card: result.cardText.slice(0, 80)
    });
    notifyBackground({
      type: 'AA_EVENT',
      event: 'click',
      text: result.text,
      stats: { clicks: state.stats.clicks, scans: state.stats.scans }
    });

    const verifyDelay = t().verifyAfterClickMs || 800;
    if (state.verifyTimer) clearTimeout(state.verifyTimer);
    state.verifyTimer = setTimeout(function () {
      state.verifyTimer = 0;
      if (myRunId !== state.runId || !state.active) return;
      const stillThere = el.isConnected && Core.isVisible(el);
      if (!stillThere) {
        state.busy = false;
        schedule(150); // 卡片消失，继续处理下一张
        return;
      }
      const maxAttempts = Math.max(1, t().maxAttempts || 2);
      if (attempt < maxAttempts) {
        const backoff = (t().retryBackoffMs || 400) * attempt;
        log('点击后按钮仍存在，' + backoff + 'ms 后重试（第 ' + (attempt + 1) + ' 次）');
        if (state.retryTimer) clearTimeout(state.retryTimer);
        state.retryTimer = setTimeout(function () {
          state.retryTimer = 0;
          if (myRunId !== state.runId || !state.active) return;
          doClick(el, result, attempt + 1, fp, myRunId);
        }, backoff);
        return;
      }
      record('gave-up', { text: result.text, attempt: attempt });
      log('已达最大尝试次数，放弃该按钮（可能是权限已被收回或按钮被拦截）');
      state.busy = false;
    }, verifyDelay);
  }

  /**
   * 真实点击：先派发指针/鼠标事件，再调用 click()。
   * Gemini 用的是 Material 按钮，click() 即可触发；补充 pointer 事件是为了兼容监听 pointerdown 的组件。
   */
  function dispatchClick(el) {
    const rect = el.getBoundingClientRect();
    const cx = rect.left + rect.width / 2;
    const cy = rect.top + rect.height / 2;
    const base = {
      bubbles: true,
      cancelable: true,
      composed: true,
      view: root,
      clientX: cx,
      clientY: cy,
      button: 0,
      buttons: 1
    };

    function fire(type, ctor, extra) {
      try {
        const opts = Object.assign({}, base, extra || {});
        el.dispatchEvent(new ctor(type, opts));
      } catch (e) { /* 个别环境不支持 PointerEvent 时忽略 */ }
    }

    fire('pointerdown', PointerEvent, { pointerType: 'mouse', isPrimary: true, pointerId: 1 });
    fire('mousedown', MouseEvent);
    fire('pointerup', PointerEvent, { pointerType: 'mouse', isPrimary: true, pointerId: 1, buttons: 0 });
    fire('mouseup', MouseEvent, { buttons: 0 });

    try {
      el.click();
    } catch (e) {
      log('click() 调用失败', e);
    }
  }

  function highlight(el) {
    try {
      const prev = el.style.outline;
      el.style.outline = '2px solid #1a73e8';
      setTimeout(function () {
        try { el.style.outline = prev || ''; } catch (e) { /* ignore */ }
      }, 500);
    } catch (e) { /* ignore */ }
  }

  function isUserHovering(el) {
    const p = state.lastPointer;
    if (!p || p.x < 0) return false;
    if (Date.now() - p.t > (s().hoverWindowMs || 700)) return false;
    const r = el.getBoundingClientRect();
    const pad = 8;
    return p.x >= r.left - pad && p.x <= r.right + pad && p.y >= r.top - pad && p.y <= r.bottom + pad;
  }

  function passRateLimit() {
    const now = Date.now();
    const max = t().maxClicksPerMinute || 40;
    state.clickTimes = state.clickTimes.filter(function (x) { return now - x < 60000; });
    if (state.clickTimes.length >= max) return false;
    const last = state.clickTimes.length ? state.clickTimes[state.clickTimes.length - 1] : 0;
    if (now - last < (t().minIntervalMs || 800)) return false;
    return true;
  }

  /* -------------------------------------------------------------- 对外接口 */

  function status() {
    return {
      active: !!(state.active && state.config && state.config.enabled),
      matched: !!state.rule,
      ruleId: state.rule ? state.rule.id : null,
      ruleName: state.rule ? state.rule.name : null,
      url: location.href,
      enabled: !!(state.config && state.config.enabled),
      dryRun: !!(state.config && state.config.dryRun),
      debug: !!(state.config && state.config.debug),
      stats: {
        clicks: state.stats.clicks,
        scans: state.stats.scans,
        since: state.stats.since
      },
      lastEvent: state.lastEvent,
      recent: state.events.slice(-8)
    };
  }

  root.AAEngine = {
    init: init,
    stop: stop,
    status: status,
    rescan: function (reason) {
      state.lastScanAt = 0;
      scan(reason || 'manual');
    },
    getState: function () { return state; }
  };
})(typeof globalThis !== 'undefined' ? globalThis : window);

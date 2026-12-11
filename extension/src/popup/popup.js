/*
 * Always Allow 自动确认 —— 弹窗逻辑
 */
(function () {
  'use strict';

  const Config = globalThis.AAConfig;

  const $ = function (id) { return document.getElementById(id); };
  const el = {
    dot: $('dot'),
    enabled: $('enabled'),
    pageState: $('pageState'),
    ruleName: $('ruleName'),
    pageClicks: $('pageClicks'),
    dryRun: $('dryRun'),
    debug: $('debug'),
    scanNow: $('scanNow'),
    openOptions: $('openOptions'),
    statsLine: $('statsLine'),
    hint: $('hint')
  };

  let currentTab = null;
  let config = null;
  let hintTimer = 0;

  function flashHint(text, ms) {
    if (hintTimer) clearTimeout(hintTimer);
    if (text) {
      el.hint.textContent = text;
      el.hint.classList.add('active');
      hintTimer = setTimeout(function () {
        el.hint.textContent = el.hint.dataset.default || '';
        el.hint.classList.remove('active');
      }, ms || 2600);
    } else {
      el.hint.textContent = el.hint.dataset.default || '';
      el.hint.classList.remove('active');
    }
  }

  async function isAllowedTab(tab) {
    if (!(tab && tab.id && tab.url && Config.isHttpUrl(tab.url))) return false;
    try {
      const origin = new URL(tab.url).origin + '/*';
      return await chrome.permissions.contains({ origins: [origin] });
    } catch (e) {
      return false;
    }
  }

  function paintStatus(status, injected, inScope) {
    const enabled = !!(config && config.enabled);
    const active = enabled && !!status && status.active;
    const isDry = active && !!(config && config.dryRun);

    el.dot.classList.toggle('on', active && !isDry);
    el.dot.classList.toggle('dry', isDry);
    el.scanNow.disabled = !inScope;

    if (!enabled) {
      el.pageState.textContent = '已停用';
      el.ruleName.textContent = '按 Alt+Shift+A 可快速启用';
      return;
    }
    if (!inScope) {
      el.pageState.textContent = '未授权页面';
      el.ruleName.textContent = '已自动隔离 · 可在设置中新增规则并授权';
      el.pageClicks.textContent = '0';
      return;
    }
    if (!injected) {
      el.pageState.textContent = '未注入脚本';
      el.ruleName.textContent = '点击「立即扫描」补注入';
      return;
    }
    if (status && status.matched) {
      el.pageState.textContent = isDry ? '试运行监控中' : (status.active ? '监控中' : '已暂停');
      el.ruleName.textContent = status.ruleName || status.ruleId || '—';
      el.pageClicks.textContent = String((status.stats && status.stats.clicks) || 0);
    } else {
      el.pageState.textContent = '未命中规则';
      el.ruleName.textContent = '当前页面未匹配任何启用规则';
    }
  }

  async function ensureInjected(tab) {
    if (!isAllowedTab(tab)) return null;
    try {
      return await chrome.tabs.sendMessage(tab.id, { type: 'AA_PING' });
    } catch (e) {
      try {
        await chrome.scripting.executeScript({
          target: { tabId: tab.id },
          files: [
            'src/shared/config.js',
            'src/content/core.js',
            'src/content/engine.js',
            'src/content/boot.js'
          ]
        });
        await new Promise(function (r) { setTimeout(r, 120); });
        return await chrome.tabs.sendMessage(tab.id, { type: 'AA_PING' });
      } catch (err) {
        return null;
      }
    }
  }

  async function refresh() {
    config = await Config.load();
    el.enabled.checked = !!config.enabled;
    el.dryRun.checked = !!config.dryRun;
    el.debug.checked = !!config.debug;

    const stats = await Config.loadStats();
    const todayClicks = stats.day === Config.localDayKey() ? (stats.todayClicks || 0) : 0;
    el.statsLine.textContent = '今日 ' + todayClicks + ' · 累计 ' + (stats.totalClicks || 0);

    const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
    currentTab = tabs && tabs[0] ? tabs[0] : null;
    if (!(await isAllowedTab(currentTab))) {
      paintStatus(null, false, false);
      return;
    }

    const status = (config && config.enabled) ? await ensureInjected(currentTab) : null;
    paintStatus(status && status.status, !!status, true);
    if (status && status.status && status.status.lastEvent) {
      const ev = status.status.lastEvent;
      if (ev.kind === 'click') flashHint('已点击：' + (ev.detail && ev.detail.text ? ev.detail.text : ''), 3000);
    }
  }

  async function patch(patchObj) {
    const cfg = await Config.load();
    Object.assign(cfg, patchObj);
    await Config.save(cfg);
    config = cfg;
    if (!cfg.enabled) {
      paintStatus(null, false, isAllowedTab(currentTab));
    }
    setTimeout(refresh, 80);
  }

  el.enabled.addEventListener('change', function () {
    patch({ enabled: el.enabled.checked });
  });

  el.dryRun.addEventListener('change', function () {
    patch({ dryRun: el.dryRun.checked }).then(function () {
      flashHint(el.dryRun.checked ? '已开启试运行' : '已恢复真实点击');
    });
  });

  el.debug.addEventListener('change', function () {
    patch({ debug: el.debug.checked });
  });

  el.scanNow.addEventListener('click', async function () {
    const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
    currentTab = tabs && tabs[0] ? tabs[0] : currentTab;
    if (!isAllowedTab(currentTab)) {
      flashHint('当前页面未授权，请先在设置中授权站点');
      return;
    }
    try {
      const ready = await ensureInjected(currentTab);
      if (!ready) {
        flashHint('该页面无法扫描');
        return;
      }
      const res = await chrome.tabs.sendMessage(currentTab.id, { type: 'AA_SCAN_NOW' });
      flashHint('已扫描 · 点击 ' + ((res && res.status && res.status.stats.clicks) || 0) + ' 次');
      setTimeout(refresh, 300);
    } catch (e) {
      flashHint('该页面无法扫描');
    }
  });

  el.openOptions.addEventListener('click', function () {
    chrome.runtime.openOptionsPage();
    window.close();
  });

  refresh();
})();

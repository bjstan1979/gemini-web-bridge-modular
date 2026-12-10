/*
 * Always Allow 自动确认 —— 内容脚本引导层
 * -------------------------------------------------------------
 * 只做三件事：
 *   1. 读配置 → 启动引擎
 *   2. 配置变更 → 热重启引擎（无需刷新页面）
 *   3. 消息桥：弹窗/设置页可触发立即扫描、查询状态
 */
(function (root) {
  'use strict';

  const Config = root.AAConfig;
  const Engine = root.AAEngine;

  if (!Config || !Engine) return;
  if (root.__AA_BOOTED__) return;
  root.__AA_BOOTED__ = true;

  function syncKeepAwake(config) {
    try {
      const rootEl = document.documentElement;
      if (!rootEl) return;
      const s = (config && config.safety) || {};
      // Opt-in only. This used to default on, which silently made every tab fake being visible
      // and focused; the payoff (one fewer repaint delay) never justified the fingerprint.
      const active = !!(config && config.enabled && s.keepPageAwake === true);
      rootEl.dataset.aaKeepAwake = active ? '1' : '0';
    } catch (e) { /* ignore */ }
  }

  function boot(config) {
    syncKeepAwake(config);
    try {
      Engine.init(config);
    } catch (e) {
      console.warn('[AlwaysAllow] 启动失败', e);
    }
  }

  Config.load().then(boot);

  // 配置热更新：改完设置不用刷新页面
  chrome.storage.onChanged.addListener(function (changes, area) {
    if (area !== 'local' || !changes[Config.STORAGE_KEY]) return;
    Config.load().then(boot);
  });

  chrome.runtime.onMessage.addListener(function (msg, sender, sendResponse) {
    if (!msg || typeof msg !== 'object') return;
    switch (msg.type) {
      case 'AA_PING':
        sendResponse({ ok: true, status: Engine.status() });
        return true;
      case 'AA_STATUS':
        sendResponse({ ok: true, status: Engine.status() });
        return true;
      case 'AA_SCAN_NOW':
        Engine.rescan('popup');
        sendResponse({ ok: true, status: Engine.status() });
        return true;
      default:
        return;
    }
  });

  // 记录一次加载，便于排查"脚本到底有没有注入"
  try {
    const p = chrome.runtime.sendMessage({ type: 'AA_HELLO', url: location.href });
    if (p && typeof p.catch === 'function') p.catch(function () {});
  } catch (e) { /* ignore */ }
})(typeof globalThis !== 'undefined' ? globalThis : window);

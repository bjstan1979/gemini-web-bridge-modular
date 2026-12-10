/*
 * Always Allow 自动确认 —— 前台保活层（MAIN world, document_start）
 * -------------------------------------------------------------
 * 目的很窄：避免 SPA 在标签页被切走后挂起渲染，从而延迟弹出工具授权确认卡片。
 * 做法只是 **阻止页面被冻结（freeze）**，不再对页面说谎。
 *
 * 为什么不再改写 document.hidden / visibilityState / hasFocus：
 * 早期版本用 Object.defineProperty 覆盖这几个 API 并返回固定值，意图是让页面“以为”
 * 自己在前台。这有两点问题：
 *   1. 这是可被页面毫秒级自证的伪造 —— `Document.prototype.hidden` 的 getter
 *      `toString()` 不再是 `[native code]`，且 `document.hidden === false` 与
 *      `document.hasFocus() === true` 同时成立却处于离屏窗口，本身就是矛盾信号。
 *   2. 它属于“主动说谎”，是从「可疑」升级为「风控」最快的一条路，而收益只是
 *      节省一次切标签页的重绘延迟。
 * 因此保活被收窄为**只拦 freeze 事件的传播，不去改任何 API 返回值**。
 * 页面仍然如实知道自己是否可见；只是不会被浏览器的冻结机制挂起。
 * visibilitychange 与 blur 一律放行：页面需要知道它被切到后台，否则它自己的节流逻辑
 * 会与真实浏览器状态不一致，反而制造出新的异常信号。
 *
 * 开关由 ISOLATED world 的 boot.js 通过 documentElement.dataset.aaKeepAwake 同步：
 *   '1' = 启用；'0' / 未设置 = 关闭（恢复原生行为）。
 */
(function () {
  'use strict';

  if (window.__AA_KEEP_AWAKE__) return;
  window.__AA_KEEP_AWAKE__ = true;

  function isActive() {
    const root = document.documentElement;
    return !!root && root.dataset.aaKeepAwake === '1';
  }

  // Only freeze is blocked. visibilitychange must keep propagating: the page needs to know it
  // was backgrounded so its own throttling logic stays consistent with the real browser state.
  function blockFreeze(e) {
    if (!isActive()) return;
    e.stopImmediatePropagation();
  }

  document.addEventListener('freeze', blockFreeze, true);
  window.addEventListener('freeze', blockFreeze, true);
})();

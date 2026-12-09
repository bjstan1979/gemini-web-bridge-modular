/*
 * Always Allow 自动确认 —— 前台保活层（MAIN world, document_start）
 * -------------------------------------------------------------
 * 当用户开启「后台标签页也点击 + 保持页面前台状态」时，
 * 让目标页面始终认为自己处于前台可见且聚焦状态，避免 SPA 在切走标签页后
 * 挂起渲染或延迟弹出工具授权确认卡片。
 *
 * 开关由 ISOLATED world 的 boot.js 通过 documentElement.dataset.aaKeepAwake 同步：
 *   '0' = 关闭（恢复原生行为）；其他值 / 未设置 = 启用。
 */
(function () {
  'use strict';

  if (window.__AA_KEEP_AWAKE__) return;
  window.__AA_KEEP_AWAKE__ = true;

  function isActive() {
    const root = document.documentElement;
    return !root || root.dataset.aaKeepAwake !== '0';
  }

  const docProto = Document.prototype;
  const origHidden = Object.getOwnPropertyDescriptor(docProto, 'hidden');
  const origVis = Object.getOwnPropertyDescriptor(docProto, 'visibilityState');
  const origWebkitHidden = Object.getOwnPropertyDescriptor(docProto, 'webkitHidden');
  const origWebkitVis = Object.getOwnPropertyDescriptor(docProto, 'webkitVisibilityState');
  const origHasFocus = docProto.hasFocus;

  try {
    if (origHidden && origHidden.configurable) {
      Object.defineProperty(docProto, 'hidden', {
        configurable: true,
        enumerable: true,
        get: function () {
          return isActive() ? false : origHidden.get.call(this);
        }
      });
    }
    if (origVis && origVis.configurable) {
      Object.defineProperty(docProto, 'visibilityState', {
        configurable: true,
        enumerable: true,
        get: function () {
          return isActive() ? 'visible' : origVis.get.call(this);
        }
      });
    }
    if (origWebkitHidden && origWebkitHidden.configurable) {
      Object.defineProperty(docProto, 'webkitHidden', {
        configurable: true,
        enumerable: true,
        get: function () {
          return isActive() ? false : origWebkitHidden.get.call(this);
        }
      });
    }
    if (origWebkitVis && origWebkitVis.configurable) {
      Object.defineProperty(docProto, 'webkitVisibilityState', {
        configurable: true,
        enumerable: true,
        get: function () {
          return isActive() ? 'visible' : origWebkitVis.get.call(this);
        }
      });
    }
    if (typeof origHasFocus === 'function') {
      docProto.hasFocus = function () {
        return isActive() ? true : origHasFocus.call(this);
      };
    }
  } catch (e) { /* ignore */ }

  function blockEvent(e) {
    if (!isActive()) return;
    e.stopImmediatePropagation();
  }

  ['visibilitychange', 'webkitvisibilitychange', 'freeze'].forEach(function (evt) {
    document.addEventListener(evt, blockEvent, true);
    window.addEventListener(evt, blockEvent, true);
  });

  window.addEventListener('blur', function (e) {
    if (!isActive()) return;
    if (e.target === window || e.target === document) {
      e.stopImmediatePropagation();
    }
  }, true);
})();

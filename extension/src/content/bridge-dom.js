/*
 * Gemini Web Local Bridge —— Content Script DOM Engine
 * -----------------------------------------------------------------
 * Injected on https://gemini.google.com/* alongside Always Allow (boot.js).
 * Responsibilities:
 *   1. Locate the rich-text composer and prepend the user's optional extra prefix
 *   2. Inject image attachments via ClipboardEvent('paste') with <input type="file"> fallback
 *   3. Stream newly generated model responses as clean Markdown (preserving code blocks,
 *      tables, headings, lists, and Google Search citation links)
 *   4. Accurate multi-step MCP turn-done detection (waits for Stop button, confirmation cards,
 *      and tool spinners to clear + settle_ms)
 *   5. Capture generated output images via Service Worker authenticated fetch
 *   6. Live model picker enumeration & switching + rate-limit/error banner watching
 */
(function (root) {
  'use strict';

  if (root.__GEMINI_BRIDGE_DOM_BOOTED__) return;
  root.__GEMINI_BRIDGE_DOM_BOOTED__ = true;

  let activeTurn = null;
  const SEL = root.GWB_SELECTORS || {
    confirmationCards: 'remy-confirmation-card-v2, remy-confirmation-card, gem-banner.remy-confirmation-card-v2, gem-banner[class*="confirmation"], [data-test-id*="confirmation"]',
    extraConfirmationContainers: 'tool-call-card, mat-dialog-container, [role="dialog"], [role="alertdialog"]',
    toolCards: 'remy-confirmation-card-v2, tool-call-card',
    toolSpinners: '.tool-loading, .image-loader, tool-call-card mat-progress-spinner, tool-call-card mat-progress-bar, tool-call-card [role="progressbar"], tool-call-card .spinner, .tool-call-status mat-progress-spinner, .tool-call-status [role="progressbar"]',
    genericSpinners: 'mat-progress-bar, mat-progress-spinner, [role="progressbar"], .loading-indicator, .tool-loading, .image-loader, .shimmer, [aria-busy="true"]',
    animatedInnerSpinner: 'mat-progress-spinner, mat-progress-bar, [role="progressbar"], .spinner, [class*="spin"], [class*="pulse"], svg[class*="spin"], svg[class*="loader"]',
    nonAnswerNodes: 'model-thoughts, tool-call-card, remy-confirmation-card-v2, remy-confirmation-card, .thoughts-header, .thought-header, button, mat-icon, svg',
    responseMedia: 'img, generated-file, a[download]'
  };

  // Read-only network stream state fed by MAIN-world net-observer.js
  const netState = {
    activeStreams: 0,
    lastStreamEndedAt: 0,
    lastChunkAt: 0,
    streamText: '',
    streamThought: '',
    streamConvId: '',
    streamHasPayload: false,
    streamEndedCleanly: false,
    streamFailed: false,
    streamSeq: 0,
    turnStreamCount: 0,
    sessionMeta: { at: '', bl: '', fSid: '' },
    onPayloadCallback: null
  };
  function resetTurnNetState() {
    netState.streamText = '';
    netState.streamThought = '';
    netState.streamHasPayload = false;
    netState.streamEndedCleanly = false;
    netState.streamFailed = false;
    netState.turnStreamCount = 0;
  }
  if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
    window.addEventListener('message', function (ev) {
      try {
        if (!ev || ev.source !== window || !ev.data || ev.data.source !== 'gwb-net-observer') return;
        if (typeof location !== 'undefined' && location.origin && location.origin !== 'null' && ev.origin && ev.origin !== location.origin) return;
        const d = ev.data;
        if (typeof d.activeStreams === 'number') netState.activeStreams = Math.max(0, d.activeStreams);
        if (typeof d.lastStreamEndedAt === 'number' && d.lastStreamEndedAt > 0) netState.lastStreamEndedAt = d.lastStreamEndedAt;
        if (d.event === 'net_session_meta' && d.meta && typeof d.meta === 'object') {
          if (d.meta.at) netState.sessionMeta.at = String(d.meta.at);
          if (d.meta.bl) netState.sessionMeta.bl = String(d.meta.bl);
          if (d.meta.fSid) netState.sessionMeta.fSid = String(d.meta.fSid);
          return;
        }
        if (d.event === 'net_start' && d.isGenStream) {
          netState.streamSeq++;
          netState.turnStreamCount++;
          netState.streamEndedCleanly = false;
          netState.lastChunkAt = Date.now();
          return;
        }
        if (d.event === 'net_payload' && d.isGenStream) {
          if (typeof d.text === 'string' && d.text) netState.streamText = d.text;
          if (typeof d.thought === 'string' && d.thought) netState.streamThought = d.thought;
          if (typeof d.conversationId === 'string' && d.conversationId) netState.streamConvId = d.conversationId;
          netState.streamHasPayload = true;
          netState.lastChunkAt = Date.now();
          if (typeof netState.onPayloadCallback === 'function') {
            try { netState.onPayloadCallback(); } catch (e2) { /* ignore */ }
          }
          return;
        }
        if (d.event === 'net_error' && d.isGenStream) {
          netState.streamFailed = true;
          netState.streamEndedCleanly = false;
          if (typeof d.finalText === 'string' && d.finalText) netState.streamText = d.finalText;
          else if (typeof d.text === 'string' && d.text) netState.streamText = d.text;
          if (typeof netState.onPayloadCallback === 'function') {
            try { netState.onPayloadCallback(); } catch (e2) { /* ignore */ }
          }
          return;
        }
        if (d.event === 'net_end' && d.isGenStream) {
          if (d.hasParsedPayload) {
            if (typeof d.finalText === 'string' && d.finalText) netState.streamText = d.finalText;
            if (typeof d.finalThought === 'string' && d.finalThought) netState.streamThought = d.finalThought;
            if (typeof d.conversationId === 'string' && d.conversationId) netState.streamConvId = d.conversationId;
            netState.streamHasPayload = true;
            netState.streamEndedCleanly = true;
            netState.lastChunkAt = Date.now();
          }
          if (typeof netState.onPayloadCallback === 'function') {
            try { netState.onPayloadCallback(); } catch (e2) { /* ignore */ }
          }
          return;
        }
        if (d.event === 'net_chunk' || d.event === 'net_start') netState.lastChunkAt = Date.now();
      } catch (e) { /* ignore */ }
    });
  }
  let lastQuotaBannerText = '';

  function sleep(ms) {
    return new Promise(function (resolve) { setTimeout(resolve, ms); });
  }

  function normText(s) {
    return String(s || '').replace(/\s+/g, ' ').trim();
  }

  function isPlaceholderAnswer(text) {
    return /^gemini\s*(?:说|said)\s*[:：]?$/i.test(normText(text));
  }

  function substantiveAnswerText(container) {
    if (!container) return '';
    const md = extractResponseMarkdown(container);
    if (md && !isPlaceholderAnswer(md)) return md;
    return '';
  }

  function isVisible(el) {
    if (!el || !el.isConnected) return false;
    const style = window.getComputedStyle(el);
    if (!style || style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') {
      return false;
    }
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  }

  const CRITICAL_BRIDGE_EVENTS = {
    TURN_DONE: true,
    TURN_ERROR: true,
    OUTPUT_IMAGES: true,
    OUTPUT_FILES: true,
    TAB_READY: true
  };

  function sendBridgeEvent(event) {
    const isCritical = !!(event && event.type && CRITICAL_BRIDGE_EVENTS[event.type]);
    const retryDelays = isCritical ? [250, 600, 1200] : [];
    const attemptSend = function (attempt) {
      try {
        const p = chrome.runtime.sendMessage({ type: 'BRIDGE_EVENT', event: event });
        if (p && typeof p.catch === 'function') {
          p.catch(function () {
            if (attempt < retryDelays.length) {
              setTimeout(function () { attemptSend(attempt + 1); }, retryDelays[attempt]);
            }
          });
        }
      } catch (e) {
        if (attempt < retryDelays.length) {
          setTimeout(function () { attemptSend(attempt + 1); }, retryDelays[attempt]);
        }
      }
    };
    attemptSend(0);
  }

  function dispatchRealClick(el) {
    if (!el) return;
    try {
      const rect = el.getBoundingClientRect();
      const cx = rect.left + rect.width / 2;
      const cy = rect.top + rect.height / 2;
      const base = {
        bubbles: true,
        cancelable: true,
        composed: true,
        view: window,
        clientX: cx,
        clientY: cy,
        button: 0,
        buttons: 1
      };
      try { el.dispatchEvent(new PointerEvent('pointerdown', Object.assign({}, base, { pointerType: 'mouse', isPrimary: true }))); } catch (e) {}
      try { el.dispatchEvent(new MouseEvent('mousedown', base)); } catch (e) {}
      try { el.dispatchEvent(new PointerEvent('pointerup', Object.assign({}, base, { pointerType: 'mouse', isPrimary: true, buttons: 0 }))); } catch (e) {}
      try { el.dispatchEvent(new MouseEvent('mouseup', Object.assign({}, base, { buttons: 0 }))); } catch (e) {}
      el.click();
    } catch (e) {
      try { el.click(); } catch (e2) {}
    }
  }

  /* ------------------------------------------------------ DOM Discovery */

  function findEditor() {
    const selectors = [
      'rich-textarea div.ql-editor[contenteditable="true"]',
      'div.ql-editor[contenteditable="true"]',
      'rich-textarea [contenteditable="true"]',
      'div[role="textbox"][contenteditable="true"]',
      '[contenteditable="true"][aria-label*="prompt" i]',
      '[contenteditable="true"][aria-label*="Ask" i]',
      '[contenteditable="true"][aria-label*="Gemini" i]',
      '[contenteditable="true"][aria-label*="输入" i]'
    ];
    for (const sel of selectors) {
      const list = document.querySelectorAll(sel);
      for (const el of list) {
        if (isVisible(el)) return el;
      }
    }
    return null;
  }

  function findSendButton() {
    const selectors = [
      'button.send-button',
      'button[aria-label*="Send message" i]',
      'button[aria-label="Send" i]',
      'button[aria-label*="发送"]',
      'button[mattooltip*="Send" i]',
      'button[data-test-id="send-button"]',
      '.send-button-container button'
    ];
    for (const sel of selectors) {
      const list = document.querySelectorAll(sel);
      for (const btn of list) {
        if (!isVisible(btn)) continue;
        // Skip stop button if it shares container
        if (isStopButtonElement(btn)) continue;
        if (btn.disabled || btn.getAttribute('aria-disabled') === 'true') continue;
        return btn;
      }
    }
    return null;
  }

  function isStopButtonElement(el) {
    if (!el || !isVisible(el)) return false;
    const aria = normText(el.getAttribute('aria-label') || el.getAttribute('mattooltip') || '').toLowerCase();
    if (/(^|\b)(stop|cancel)(\s*(response|generating|task))?(\b|$)|停止(生成|回答|任务)?|取消任务/.test(aria)) return true;
    const stopIcons = el.querySelectorAll(
      '.stop-icon, mat-icon[fonticon="stop"], mat-icon[data-mat-icon-name="stop"], mat-icon[fonticon="stop_circle"], mat-icon[data-mat-icon-name="stop_circle"]'
    );
    for (const ic of stopIcons) {
      if (isVisible(ic)) return true;
    }
    return false;
  }

  function isStopButtonVisible() {
    const candidates = document.querySelectorAll(
      'button[aria-label*="Stop" i], button[aria-label*="停止"], button.stop, .stop-icon, mat-icon[fonticon="stop"], button.send-button'
    );
    for (const el of candidates) {
      if (!isVisible(el)) continue;
      if (isStopButtonElement(el)) return true;
    }
    return false;
  }

  const CONFIRMATION_ACTION_RE = /(^|\b)(allow|always\s*allow|approve|confirm|continue|deny|decline|reject|cancel)(\b|$)|允许|始终允许|总是允许|永久允许|确认|继续执行|同意|拒绝|取消|不允许/i;
  const APPROVAL_ACTION_RE = /(^|\b)(allow|always\s*allow|approve|confirm|continue)(\b|$)|允许|始终允许|总是允许|永久允许|确认|继续执行|同意/i;
  const CONFIRMATION_PROMPT_TEXT_RE = /确定要继续|继续执行此操作|are you sure|want to continue|allow\s+.+\s+to|permission/i;

  function isButtonEnabled(btn) {
    if (!btn || !isVisible(btn) || btn.disabled) return false;
    if (btn.getAttribute && btn.getAttribute('aria-disabled') === 'true') return false;
    if (btn.classList && (btn.classList.contains('mat-mdc-button-disabled') || btn.classList.contains('lm-disabled') || btn.classList.contains('gem-button-disabled'))) {
      return false;
    }
    if (btn.closest && btn.closest('.lm-disabled, .gem-button-disabled, .mat-mdc-button-disabled, [aria-disabled="true"]')) {
      return false;
    }
    return true;
  }

  function buttonLabelText(btn) {
    if (!btn) return '';
    return normText((btn.innerText || btn.textContent || '') + ' ' + (btn.getAttribute ? (btn.getAttribute('aria-label') || '') : ''));
  }

  function isNodeAfter(anchor, candidate) {
    if (!anchor || !candidate || anchor === candidate) return false;
    if (typeof anchor.contains === 'function' && anchor.contains(candidate)) return false;
    if (typeof candidate.contains === 'function' && candidate.contains(anchor)) return false;
    if (typeof anchor.compareDocumentPosition !== 'function') return false;
    const FOLLOWING = (typeof Node !== 'undefined' && Node.DOCUMENT_POSITION_FOLLOWING) || 4;
    return (anchor.compareDocumentPosition(candidate) & FOLLOWING) !== 0;
  }

  function isDialogElement(el) {
    if (!el) return false;
    const tag = String(el.tagName || '').toUpperCase();
    if (tag === 'MAT-DIALOG-CONTAINER') return true;
    const role = el.getAttribute ? String(el.getAttribute('role') || '') : '';
    return /dialog/i.test(role);
  }

  function hasNonEmptyAnswerAfterCard(cardEl, scopeResp) {
    if (!cardEl || !scopeResp || typeof scopeResp.querySelectorAll !== 'function') return false;
    const contentNodes = scopeResp.querySelectorAll('message-content, .model-response-text, .markdown');
    for (const node of contentNodes) {
      if (!node || !isNodeAfter(cardEl, node)) continue;
      if (typeof node.closest === 'function' && node.closest('model-thoughts, tool-call-card, remy-confirmation-card-v2, remy-confirmation-card')) {
        continue;
      }
      const txt = normText(node.innerText || node.textContent || '');
      if (txt) return true;
    }
    return false;
  }

  function getVisibleConfirmationCards(scopeResp) {
    const visible = [];
    const seen = new Set();
    const resps = getResponseContainers();
    const lastResp = scopeResp || (resps.length ? resps[resps.length - 1] : null);
    const userTurnEls = (typeof document.querySelectorAll === 'function')
      ? Array.from(document.querySelectorAll('user-query, .user-query-container, [data-test-id="user-query"]'))
      : [];
    const lastUserEl = userTurnEls.length ? userTurnEls[userTurnEls.length - 1] : null;

    function isStaleCard(el) {
      if (!el || isDialogElement(el)) return false;
      // 1) A card inside an earlier response turn is historical, not awaiting approval.
      if (lastResp && typeof el.closest === 'function') {
        const ownerResp = el.closest('model-response, .response-container');
        if (ownerResp && ownerResp !== lastResp) return true;
      }
      // 2) If a newer user turn (e.g. clicking "始终允许" / "Always allow") or newer
      //    response container appears after this card in DOM order, it is already resolved.
      if (lastUserEl && isNodeAfter(el, lastUserEl)) return true;
      if (lastResp && isNodeAfter(el, lastResp)) return true;
      // 3) Even within the latest response turn, if the model already emitted a final
      //    answer block after this card, the confirmation was already handled.
      if (lastResp && hasNonEmptyAnswerAfterCard(el, lastResp)) return true;
      return false;
    }

    const cardSelectors =
      'remy-confirmation-card-v2, remy-confirmation-card, gem-banner.remy-confirmation-card-v2, gem-banner[class*="confirmation"], [data-test-id*="confirmation"]';
    const cards = document.querySelectorAll(cardSelectors);
    for (const c of cards) {
      if (!c || seen.has(c) || !isVisible(c) || isStaleCard(c)) continue;
      if (c.parentElement && c.closest) {
        const parentCard = c.parentElement.closest('remy-confirmation-card-v2, remy-confirmation-card');
        if (parentCard && isVisible(parentCard)) continue;
      }
      const btns = Array.from(c.querySelectorAll('button, [role="button"]')).filter(isButtonEnabled);
      const hasActionBtn = btns.some(function (b) { return CONFIRMATION_ACTION_RE.test(buttonLabelText(b)); });
      if (btns.length >= 2 || hasActionBtn) {
        seen.add(c);
        visible.push(c);
      }
    }

    const extraContainers = document.querySelectorAll('tool-call-card, mat-dialog-container, [role="dialog"], [role="alertdialog"]');
    for (const ec of extraContainers) {
      if (!ec || seen.has(ec) || !isVisible(ec) || isStaleCard(ec)) continue;
      if (ec.closest && ec.closest('remy-confirmation-card-v2, remy-confirmation-card')) continue;
      const btns = Array.from(ec.querySelectorAll('button, [role="button"]')).filter(isButtonEnabled);
      const hasApproveBtn = btns.some(function (b) { return APPROVAL_ACTION_RE.test(buttonLabelText(b)); });
      if (!hasApproveBtn) continue;
      const isDialog = isDialogElement(ec);
      if (isDialog) {
        const txt = normText(ec.textContent || '');
        if (btns.length < 2 && !CONFIRMATION_PROMPT_TEXT_RE.test(txt)) continue;
      }
      seen.add(ec);
      visible.push(ec);
    }

    return visible;
  }

  function getResponseContainers() {
    const primary = Array.from(document.querySelectorAll('model-response'));
    if (primary.length) return primary;
    const secondary = Array.from(document.querySelectorAll('.response-container, message-content'));
    return secondary;
  }

  function getOutermostUserTurnElements() {
    if (typeof document.querySelectorAll !== 'function') return [];
    const raw = Array.from(document.querySelectorAll('user-query, .user-query-container, [data-test-id="user-query"]'));
    return raw.filter(function (el) {
      return !raw.some(function (other) {
        return other !== el && typeof other.contains === 'function' && other.contains(el);
      });
    });
  }

  function countExistingUserTurns() {
    return getOutermostUserTurnElements().length;
  }

  function isIndeterminateActiveSpinner(sp) {
    if (!sp || !isVisible(sp)) return false;
    if (sp.getAttribute && sp.getAttribute('aria-hidden') === 'true') return false;
    const mode = sp.getAttribute ? String(sp.getAttribute('mode') || '').toLowerCase() : '';
    if (mode === 'determinate') return false;
    const valNow = sp.getAttribute ? sp.getAttribute('aria-valuenow') : null;
    if (valNow !== null && valNow !== '') {
      const n = Number(valNow);
      const valMax = sp.getAttribute ? sp.getAttribute('aria-valuemax') : null;
      const maxN = (valMax !== null && valMax !== '') ? Number(valMax) : 100;
      if (!Number.isNaN(n) && !Number.isNaN(maxN) && maxN > 0 && n >= maxN) return false;
    }
    return true;
  }

  function hasAnimatedChipSpinner(container, chipSelector, textPattern) {
    if (!container) return false;
    const chips = container.querySelectorAll(chipSelector);
    for (const ch of chips) {
      if (!isVisible(ch)) continue;
      const txt = normText(ch.textContent).toLowerCase();
      if (!textPattern.test(txt)) continue;
      const anim = ch.querySelector(
        'mat-progress-spinner, mat-progress-bar, [role="progressbar"], .spinner, [class*="spin"], [class*="pulse"], svg[class*="spin"], svg[class*="loader"]'
      );
      if (anim && isIndeterminateActiveSpinner(anim)) {
        return true;
      }
    }
    return false;
  }

  function hasActiveToolExecution(container) {
    if (getVisibleConfirmationCards(container).length > 0) return true;
    const rootEl = container || document;
    const toolSpinners = rootEl.querySelectorAll(
      '.tool-loading, .image-loader, tool-call-card mat-progress-spinner, tool-call-card mat-progress-bar, tool-call-card [role="progressbar"], tool-call-card .spinner, .tool-call-status mat-progress-spinner, .tool-call-status [role="progressbar"]'
    );
    for (const sp of toolSpinners) {
      if (!isIndeterminateActiveSpinner(sp)) continue;
      if (container && container.contains && !container.contains(sp)) continue;
      return true;
    }
    return hasAnimatedChipSpinner(
      container,
      'tool-call-card, .tool-call-status',
      /\b(running|calling|executing|searching|loading|pending|invoking)\b|正在运行|正在调用|执行中|等待确认/
    );
  }

  function hasActiveToolOrThinkingSpinner(container) {
    if (hasActiveToolExecution(container)) return true;
    const rootEl = container || document;
    const spinners = rootEl.querySelectorAll(
      'mat-progress-bar, mat-progress-spinner, [role="progressbar"], .loading-indicator, .tool-loading, .image-loader, .shimmer, [aria-busy="true"]'
    );
    for (const sp of spinners) {
      if (!isIndeterminateActiveSpinner(sp)) continue;
      // Ignore composer upload spinners if checking response container
      if (container && container.contains && !container.contains(sp)) continue;
      return true;
    }
    // Check explicit "Running ..." / "Using ..." / "Thinking" live status inside latest response
    return hasAnimatedChipSpinner(
      container,
      'tool-call-card, .tool-call-status, .thinking-indicator, model-thoughts[aria-busy="true"]',
      /\b(running|calling|executing|searching|loading)\b|正在运行|正在调用|思考中/
    );
  }

  function detectComposerOrPageError(container) {
    // Risk-control interstitial check runs FIRST and ignores the composer/response container:
    // when Google serves a CAPTCHA / "unusual traffic" / /sorry/ page the conversation UI is
    // gone, so any in-composer lookup would miss it and the turn would look like an empty answer.
    const risk = detectRiskControlPage();
    if (risk) return risk;

    // Check snackbars / alert banners / error messages
    const errorNodes = document.querySelectorAll(
      '.mat-mdc-snack-bar-label, [role="alert"], .error-message, .rate-limit-banner, .quota-banner, message-error'
    );
    for (const el of errorNodes) {
      if (!isVisible(el)) continue;
      const txt = normText(el.textContent);
      if (!txt || txt.length < 6) continue;
      const lower = txt.toLowerCase();
      if (/(context\s*length|conversation.*too\s*long|token\s*limit|对话过长|上下文已满|超出长度)/.test(lower)) {
        return { code: 'context_limit', error: txt };
      }
      if (/(limit\s*reached|reached\s*your\s*limit|try\s*again\s*(at|after|later)|quota|usage\s*limit|达到上限|限额)/.test(lower)) {
        emitQuotaNoticeIfNew(txt);
        return { code: 'quota_limit', error: txt };
      }
      if (/(something\s*went\s*wrong|unable\s*to\s*process|network\s*error|出错|无法处理)/.test(lower)) {
        return { code: 'upstream_error', error: txt };
      }
    }
    if (container) {
      const errInResp = container.querySelector('.error-container, [data-test-id="error-message"]');
      if (errInResp && isVisible(errInResp)) {
        const txt = normText(errInResp.textContent);
        if (txt) return { code: 'upstream_error', error: txt };
      }
    }
    return null;
  }

  // --- Google risk-control / anti-abuse interstitials -------------------------
  // These are NOT ordinary errors: they mean Google has decided this session looks automated.
  // Continuing to send prompts turns a soft challenge into an enforcement action, so every
  // caller must stop instead of retrying. Detected by URL first (cheapest and most reliable),
  // then by page text, because the interstitial replaces the whole conversation UI.
  const RISK_URL_RE = /(?:\/sorry\/|\/v2\/sorry|recaptcha|\/challenge|consent\.google\.com)/i;
  const RISK_TEXT_RE = new RegExp(
    'unusual traffic' +
    '|not a robot' +
    '|automated queries' +
    '|verify (?:that )?you(?:\'re| are) (?:a )?(?:human|not a robot)' +
    '|our systems have detected' +
    '|this request looks like it might be' +
    '|检测到.{0,6}(?:异常|可疑)' +
    '|(?:请|需要)(?:完成|进行).{0,8}验证' +
    '|验证码',
    'i'
  );

  function riskControlMessage() {
    const href = String((window.location && window.location.href) || '');
    if (RISK_URL_RE.test(href)) {
      return 'Google 将本次会话重定向到人机验证页面: ' + href;
    }
    const body = document.body;
    if (!body) return '';
    const txt = normText(body.innerText || body.textContent || '').slice(0, 4000);
    if (!txt) return '';
    const m = txt.match(RISK_TEXT_RE);
    if (!m) return '';
    const idx = Math.max(0, txt.toLowerCase().indexOf(String(m[0]).toLowerCase()));
    return txt.slice(idx, idx + 200).trim();
  }

  function detectRiskControlPage() {
    const msg = riskControlMessage();
    if (!msg) return null;
    return { code: 'captcha_required', error: msg };
  }

  function emitQuotaNoticeIfNew(text) {
    const cleaned = normText(text);
    if (!cleaned || cleaned === lastQuotaBannerText) return;
    lastQuotaBannerText = cleaned;
    const resetMatch = cleaned.match(/(?:until|after|at|重置时间|恢复时间)\s*([^.。\n]{2,40})/i);
    sendBridgeEvent({
      type: 'QUOTA_NOTICE',
      message: cleaned,
      resetAt: resetMatch ? normText(resetMatch[1]) : ''
    });
  }

  /* --------------------------------------------------- Model Switcher */

  function findModelPickerButton() {
    const selectors = [
      'bard-mode-switcher button',
      '[data-test-id="bard-mode-menu-button"]',
      'button[aria-label*="model" i]',
      'button[aria-label*="模式"]',
      'button[aria-label*="模型"]',
      'button.input-area-switch',
      'model-picker button',
      '.logo-pill-btn'
    ];
    for (const sel of selectors) {
      const list = document.querySelectorAll(sel);
      for (const btn of list) {
        if (!isVisible(btn)) continue;
        const txt = normText(btn.textContent);
        if (txt && txt.length <= 50) return btn;
      }
    }
    // Fallback: look in header/composer bar for known Gemini tier labels
    const btns = document.querySelectorAll('button');
    for (const btn of btns) {
      if (!isVisible(btn)) continue;
      const txt = normText(btn.textContent);
      if (/^(Fast|Thinking|Pro|Flash|2\.5\s*(Pro|Flash)|3\.\d+|Gemini\s*\d|快速|思考|专业)/i.test(txt) && txt.length <= 40) {
        return btn;
      }
    }
    return null;
  }

  function getActiveModelAndThinking() {
    const btn = findModelPickerButton();
    if (!btn) return { activeModel: '', thinkingLevel: '' };
    const clone = btn.cloneNode(true);
    clone.querySelectorAll('mat-icon, svg, .mat-icon').forEach(function (n) { n.remove(); });
    // Collect distinct text segments to avoid mashing "Neon" + "Medium" into "NeonMedium"
    const raw = normText(clone.textContent);
    const levelRe = /(Minimal|Low|Medium|High|Max|极简|低|中|高|最高)$/i;
    const m = raw.match(levelRe);
    if (m && raw.length > m[1].length) {
      const modelPart = normText(raw.slice(0, raw.length - m[1].length));
      return { activeModel: modelPart || raw, thinkingLevel: m[1] };
    }
    return { activeModel: raw, thinkingLevel: '' };
  }

  function getActiveModelLabel() {
    return getActiveModelAndThinking().activeModel;
  }

  function getActiveThinkingLevel() {
    return getActiveModelAndThinking().thinkingLevel;
  }

  async function closeVisibleMenus() {
    const backdrops = document.querySelectorAll('.cdk-overlay-backdrop.cdk-overlay-backdrop-showing, .cdk-overlay-backdrop');
    backdrops.forEach(function (bd) {
      try { bd.click(); } catch (e) {}
    });
    const escOpts = { key: 'Escape', code: 'Escape', keyCode: 27, which: 27, bubbles: true, cancelable: true };
    try { document.dispatchEvent(new KeyboardEvent('keydown', escOpts)); } catch (e) {}
    try { if (document.body) document.body.dispatchEvent(new KeyboardEvent('keydown', escOpts)); } catch (e) {}
    try { window.dispatchEvent(new KeyboardEvent('keydown', escOpts)); } catch (e) {}
    await sleep(180);
  }

  function extractMenuItemSegments(el) {
    const clone = el.cloneNode(true);
    clone.querySelectorAll('mat-icon, svg, .mat-icon').forEach(function (n) { n.remove(); });
    const segments = [];
    if (typeof document !== 'undefined' && document.createTreeWalker && typeof NodeFilter !== 'undefined') {
      const walker = document.createTreeWalker(clone, NodeFilter.SHOW_TEXT, null);
      let tNode;
      while ((tNode = walker.nextNode())) {
        const seg = normText(tNode.nodeValue);
        if (seg && segments[segments.length - 1] !== seg) {
          segments.push(seg);
        }
      }
    } else {
      const walk = function (node) {
        if (!node) return;
        if (node.nodeType === Node.TEXT_NODE) {
          const seg = normText(node.nodeValue);
          if (seg && segments[segments.length - 1] !== seg) segments.push(seg);
          return;
        }
        if (node.childNodes) {
          for (let i = 0; i < node.childNodes.length; i++) walk(node.childNodes[i]);
        }
      };
      walk(clone);
    }
    return segments;
  }

  function collectVisibleMenuItems(beforeButtons) {
    const items = [];
    const seen = new Set();
    const nodes = document.querySelectorAll(
      '.cdk-overlay-container [role="menuitem"], .cdk-overlay-container [role="menuitemradio"], .cdk-overlay-container [role="option"], .cdk-overlay-container button, .cdk-overlay-container .mat-mdc-menu-item, .cdk-overlay-container [tabindex="0"], [role="menu"] [role="menuitem"], [role="menu"] [role="menuitemradio"], [role="menu"] button, [role="listbox"] [role="option"], [role="dialog"] button, .mat-mdc-menu-panel button, .mat-mdc-menu-panel [role="menuitem"], .mat-mdc-menu-panel [role="menuitemradio"], bard-mode-switcher-menu button, bard-mode-switcher-menu [role="menuitem"], bard-mode-switcher-menu [role="menuitemradio"], [data-test-id*="bard-mode-option"]'
    );
    const allCandidates = Array.from(nodes);
    if (beforeButtons) {
      document.querySelectorAll('button, [role="menuitem"], [role="menuitemradio"], [role="option"]').forEach(function (el) {
        if (!beforeButtons.has(el)) allCandidates.push(el);
      });
    }
    for (const el of allCandidates) {
      if (!isVisible(el)) continue;
      // Avoid duplicate parent/child matches when an inner button sits inside a menuitem wrapper
      if (allCandidates.some(function (other) { return other !== el && el.contains(other) && isVisible(other); })) {
        continue;
      }
      const iconTexts = Array.from(el.querySelectorAll('mat-icon, .mat-icon'))
        .map(function (n) { return normText(n.textContent).toLowerCase(); });
      const locked = !!(
        el.disabled ||
        el.getAttribute('aria-disabled') === 'true' ||
        iconTexts.some(function (t) { return t === 'lock' || t === 'lock_outline' || t === 'locked'; })
      );
      const selected = !!(
        el.getAttribute('aria-checked') === 'true' ||
        el.getAttribute('aria-selected') === 'true' ||
        iconTexts.some(function (t) { return t === 'check' || t === 'done' || t === 'check_circle'; })
      );
      const segments = extractMenuItemSegments(el);
      const fullText = normText(segments.join(' '));
      if (!fullText || fullText.length > 220) continue;
      // Preserve both title and model subtitle (e.g. "Everyday help — 4 Hydrogen", "Deeper analysis — 4 Neon")
      let label = segments.length >= 2
        ? (segments[0] + ' — ' + segments[1])
        : segments[0];
      label = normText(label).slice(0, 80);
      if (locked && label.indexOf('(locked)') === -1) {
        label = label + ' (locked)';
      }
      const key = label.toLowerCase();
      if (!label || seen.has(key)) continue;
      seen.add(key);
      items.push({ el: el, label: label, description: fullText, locked: locked, selected: selected });
    }
    return items;
  }

  function filterModelMenuItems(items) {
    return items.filter(function (it) {
      const l = it.label.trim();
      if (/^(full table|list view|close|dismiss|upgrade|unlock\b|learn more)/i.test(l)) return false;
      if (/^\d{1,3}\s*—\s*[A-Z][a-z]?$/i.test(l)) return false;
      return true;
    });
  }

  async function openModelPickerMenu(btn) {
    // Ensure no stale overlay from an earlier call is still open and intercepting clicks
    await closeVisibleMenus();
    const before = new Set(document.querySelectorAll('button, [role="menuitem"], [role="menuitemradio"], [role="option"]'));
    dispatchRealClick(btn);
    const deadline = Date.now() + 1400;
    let retriedPlainClick = false;
    let rawItems = [];
    while (Date.now() < deadline) {
      await sleep(120);
      rawItems = collectVisibleMenuItems(before);
      if (rawItems.length) break;
      const overlayItems = collectVisibleMenuItems(null);
      if (overlayItems.length) {
        rawItems = overlayItems;
        break;
      }
      if (!retriedPlainClick && Date.now() > deadline - 700) {
        retriedPlainClick = true;
        try { btn.click(); } catch (e) {}
      }
    }
    if (!rawItems.length) return [];

    // Gemini 4 model picker can open in periodic-table ("Full table") view;
    // switch to "List view" so we get the clean human-readable model list.
    const listViewBtn = rawItems.find(function (it) { return /^list\s*view$/i.test(it.label); });
    const hasPeriodicCells = rawItems.some(function (it) { return /^\d{1,3}\s*—\s*[A-Z][a-z]?$/i.test(it.label); });
    if (listViewBtn && hasPeriodicCells) {
      dispatchRealClick(listViewBtn.el);
      await sleep(300);
      const afterList = collectVisibleMenuItems(before);
      if (afterList.length) rawItems = afterList;
    }

    return filterModelMenuItems(rawItems);
  }

  /* --------------------------------------------------- Chat / Task Mode */

  function findChatModeButtons() {
    const out = { chat: null, task: null };
    const candidates = document.querySelectorAll(
      'button, a, label, mat-button-toggle, [role="tab"], [role="radio"], [role="button"], [tabindex="0"], span, div'
    );
    for (const el of candidates) {
      if (!isVisible(el)) continue;
      // Ignore large containers; Chat/Task pills are compact (~24-220px wide, <76px tall)
      const r = el.getBoundingClientRect();
      if (r.width < 20 || r.width > 220 || r.height < 16 || r.height > 76) continue;
      const clone = el.cloneNode(true);
      if (clone.querySelectorAll) {
        clone.querySelectorAll('mat-icon, svg, .mat-icon').forEach(function (n) { n.remove(); });
      }
      const rawTxt = normText(clone.textContent).toLowerCase();
      if (rawTxt !== 'chat' && rawTxt !== 'task' && rawTxt !== '对话' && rawTxt !== '聊天' && rawTxt !== '任务') {
        continue;
      }
      const clickTarget = el.closest('button, a, mat-button-toggle, [role="tab"], [role="radio"], [role="button"], label') || el;
      if ((rawTxt === 'chat' || rawTxt === '对话' || rawTxt === '聊天') && !out.chat) {
        out.chat = clickTarget;
      } else if ((rawTxt === 'task' || rawTxt === '任务') && !out.task) {
        out.task = clickTarget;
      }
      if (out.chat && out.task) break;
    }
    return out;
  }

  function getActiveChatMode() {
    const btns = findChatModeButtons();
    // Inside an existing chat (/app/<id>), Chat/Task pills are hidden — return '' so we don't overwrite 'Task' with 'Chat'!
    if (!btns.chat && !btns.task) return '';
    const isActiveBtn = function (el) {
      if (!el) return false;
      if (el.getAttribute('aria-selected') === 'true' || el.getAttribute('aria-pressed') === 'true' || el.getAttribute('aria-checked') === 'true') {
        return true;
      }
      const cls = String(el.className || '').toLowerCase();
      if (/(selected|active|checked|mdc-tab--active)/.test(cls)) return true;
      return false;
    };
    if (isActiveBtn(btns.task)) return 'Task';
    if (isActiveBtn(btns.chat)) return 'Chat';
    // Fallback: compare background color / elevation between chat and task pills
    if (btns.chat && btns.task) {
      const bgChat = window.getComputedStyle(btns.chat).backgroundColor;
      const bgTask = window.getComputedStyle(btns.task).backgroundColor;
      if (bgTask !== bgChat && bgChat === 'rgba(0, 0, 0, 0)') return 'Task';
    }
    return 'Chat';
  }

  async function switchChatMode(_target) {
    // Permanently welded to Task mode (Chat mode disabled).
    const want = 'task';
    const appPath = location.pathname.replace(/^\/u\/\d+/, '');
    const onNewChatPage = /^\/app\/?$/.test(appPath);
    let btns = findChatModeButtons();
    let el = btns.task;

    // Gemini only renders the Chat/Task pill toggle on the New Chat landing page (/app).
    // If we are inside an existing chat, click New Chat first.
    if (!el && !onNewChatPage) {
      await openNewChat(true);
    }

    // Even when already on /app (e.g. right after /new or initial page boot),
    // Angular may still be asynchronously hydrating the Chat/Task pills — wait briefly!
    if (!el) {
      const deadline = Date.now() + 4000;
      while (Date.now() < deadline) {
        await sleep(200);
        btns = findChatModeButtons();
        el = btns.task;
        if (el) break;
      }
    }

    if (!el) {
      return {
        ok: false,
        needsNavigateToApp: !onNewChatPage,
        chatMode: getActiveChatMode(),
        error: 'Chat/Task toggle button not found on page.'
      };
    }
    dispatchRealClick(el);
    await sleep(350);
    return { ok: true, chatMode: 'Task' };
  }

  function extractConversationIdFromUrl(urlStr) {
    const m = String(urlStr || '').match(/\/app\/([a-zA-Z0-9_-]{6,})/);
    return m ? m[1] : '';
  }

  function cleanUserTurnText(el, preserveNewlines) {
    if (!el) return '';
    if (preserveNewlines) {
      let raw = String(el.innerText || el.textContent || '').replace(/\r\n?/g, '\n');
      raw = raw.replace(/^\s*(?:You\s+said|你说)\s*[:：]?\s*(?:\n+)?/i, '');
      raw = raw.replace(/\n{3,}/g, '\n\n');
      return dedupeRepeatedPrompt(raw.trim());
    }
    let txt = normText(el.innerText || el.textContent || '');
    txt = txt.replace(/^(?:You\s+said|你说)\s*[:：]?\s*/i, '');
    return dedupeRepeatedPrompt(txt.trim());
  }

  // Gemini renders the user's message twice inside one user-query (visible copy + visually hidden
  // accessibility copy, or a truncated "…" preview + full copy; @extension chips also drop "@" in
  // one copy, and newlines may be collapsed in one copy). Keep only the richest single copy.
  function dedupeRepeatedPrompt(text) {
    const s0 = String(text || '').trim();
    if (!s0) return '';

    const stripMentionAt = function (str) {
      return String(str || '').replace(/(^|[\s(>❯「『（【])@([A-Za-z0-9_.-]{2,})/g, '$1$2');
    };
    const canonNoWs = function (str) {
      return stripMentionAt(str).replace(/\s+/g, '');
    };
    const pickRicherCopy = function (a, b) {
      const aAt = /(^|[\s(>❯])@[A-Za-z0-9_.-]{2,}/.test(a) ? 1 : 0;
      const bAt = /(^|[\s(>❯])@[A-Za-z0-9_.-]{2,}/.test(b) ? 1 : 0;
      const aNl = (a.match(/\n/g) || []).length;
      const bNl = (b.match(/\n/g) || []).length;
      if (aNl !== bNl) return aNl > bNl ? a : b;
      if (aAt !== bAt) return aAt > bAt ? a : b;
      return a.length >= b.length ? a : b;
    };

    let candidate = s0;
    for (let guard = 0; guard < 4; guard++) {
      let reduced = null;

      // 1) Paragraph-separated duplicate or truncated-preview + full-copy (handles odd paragraph counts)
      const parts = candidate.split(/\n\s*\n/).map(function (p) { return p.trim(); }).filter(Boolean);
      if (parts.length >= 2) {
        for (let k = 1; k < parts.length; k++) {
          const first = parts.slice(0, k).join('\n\n');
          const second = parts.slice(k).join('\n\n');
          const cFirst = canonNoWs(first);
          const cSecond = canonNoWs(second);
          if (cFirst.length >= 4 && cFirst === cSecond) {
            reduced = pickRicherCopy(first, second);
            break;
          }
          if (/(?:…|\.{3})\s*$/.test(first)) {
            const pref = canonNoWs(first.replace(/(?:…|\.{3})\s*$/, ''));
            if (pref.length >= 12 && cSecond.startsWith(pref)) {
              reduced = second;
              break;
            }
          }
          if (/(?:…|\.{3})\s*$/.test(second)) {
            const pref = canonNoWs(second.replace(/(?:…|\.{3})\s*$/, ''));
            if (pref.length >= 12 && cFirst.startsWith(pref)) {
              reduced = first;
              break;
            }
          }
        }
      }

      // 2) Glued truncated preview ("…") immediately followed by full copy (no \n\n separator)
      if (reduced === null) {
        const ellRe = /…|\.{3}/g;
        let m;
        while ((m = ellRe.exec(candidate)) !== null) {
          const before = candidate.slice(0, m.index);
          const after = candidate.slice(m.index + m[0].length).trimStart();
          if (!after) continue;
          const cBefore = canonNoWs(before);
          if (cBefore.length < 12) continue;
          const cAfter = canonNoWs(after);
          if (cAfter.startsWith(cBefore)) {
            reduced = after;
            break;
          }
        }
      }

      // 3) Glued full duplicate (e.g. "@Gembridge xxxGembridge xxx" or multi-line + single-line)
      if (reduced === null) {
        const chars = [];
        const mapIdx = [];
        for (let i = 0; i < candidate.length; i++) {
          const ch = candidate[i];
          if (/\s/.test(ch)) continue;
          if (ch === '@') {
            const prev = i > 0 ? candidate[i - 1] : '';
            const rest = candidate.slice(i + 1);
            if ((!prev || /[\s(>❯「『（【]/.test(prev)) && /^[A-Za-z0-9_.-]{2,}/.test(rest)) {
              continue;
            }
          }
          chars.push(ch);
          mapIdx.push(i);
        }
        const cLen = chars.length;
        if (cLen >= 8 && cLen % 2 === 0) {
          const half = cLen / 2;
          let same = true;
          for (let j = 0; j < half; j++) {
            if (chars[j] !== chars[half + j]) { same = false; break; }
          }
          if (same) {
            const splitPos = mapIdx[half];
            const first = candidate.slice(0, splitPos).trim();
            const second = candidate.slice(splitPos).trim();
            if (first && second) {
              reduced = pickRicherCopy(first, second);
            }
          }
        }
      }

      if (reduced === null || reduced === candidate) break;
      candidate = reduced;
    }

    return candidate;
  }

  function trimPreviewText(str, maxChars, fromTail) {
    const s = String(str || '').trim();
    if (!s || !maxChars || maxChars <= 0 || s.length <= maxChars) return s;
    if (fromTail) {
      return '...' + s.slice(s.length - maxChars);
    }
    return s.slice(0, maxChars) + '...';
  }

  function getConversationTitle(convId, firstUserText) {
    const cleanCandidate = function (raw) {
      let t = normText(raw || '');
      if (!t) return '';
      t = t.replace(/^(?:Google\s+)?Gemini\s*[-–|:]\s*/i, '').replace(/\s*[-–|:]\s*(?:Google\s+)?Gemini$/i, '').trim();
      if (!t || /^(?:Google\s+)?Gemini$/i.test(t)) return '';
      return t.slice(0, 120);
    };

    const readCleanText = function (el) {
      const clone = typeof el.cloneNode === 'function' ? el.cloneNode(true) : null;
      if (clone && typeof clone.querySelectorAll === 'function') {
        clone.querySelectorAll('mat-icon, svg').forEach(function (n) { n.remove(); });
      }
      return cleanCandidate(clone ? clone.textContent : (el.textContent || el.innerText));
    };

    try {
      if (convId && typeof document.querySelectorAll === 'function') {
        const links = document.querySelectorAll('a[href*="/app/' + convId + '"]');
        for (const a of links) {
          const t = readCleanText(a);
          if (t) return t;
        }
      }
      if (typeof document.querySelector === 'function') {
        const titleEl = document.querySelector(
          '[data-test-id="conversation-title"], .conversation-title, .chat-title, [data-test-id="conversation"].selected, .conversation.selected'
        );
        if (titleEl) {
          const t = readCleanText(titleEl);
          if (t) return t;
        }
      }
      const docTitle = typeof document.title === 'string' ? cleanCandidate(document.title) : '';
      if (docTitle) return docTitle;
    } catch (e) { /* ignore */ }

    if (firstUserText) {
      return trimPreviewText(firstUserText, 64, false);
    }
    return convId ? ('Chat ' + convId.slice(0, 8)) : 'New Chat';
  }

  function getActiveConversationMeta() {
    const url = (typeof location !== 'undefined' && location.href) ? String(location.href) : '';
    const convId = extractConversationIdFromUrl(url);
    const userTurnCount = countExistingUserTurns();
    const respCount = getResponseContainers().length;
    const isNewChat = !convId && userTurnCount === 0 && respCount === 0;
    let firstUserText = '';
    if (!isNewChat && typeof document.querySelector === 'function') {
      const firstEl = document.querySelector('user-query, .user-query-container, [data-test-id="user-query"]');
      if (firstEl) firstUserText = cleanUserTurnText(firstEl);
    }
    const title = isNewChat ? 'New Chat' : getConversationTitle(convId, firstUserText);
    return {
      conversationId: convId,
      conversationTitle: title || (convId ? ('Chat ' + convId.slice(0, 8)) : 'New Chat'),
      isNewChat: isNewChat
    };
  }

  function extractResponseFallbackText(respEl) {
    if (!respEl) return '';
    let fbRaw = '';
    const stripSel =
      'model-thoughts, tool-call-card, remy-confirmation-card-v2, remy-confirmation-card, ' +
      '.thoughts-header, .thought-header, .thoughts-container, [data-test-id*="thought"], ' +
      '[class*="thought"], [class*="thinking"], [class*="trajectory"], ' +
      'button, mat-icon, svg';
    if (typeof respEl.cloneNode === 'function') {
      const clone = respEl.cloneNode(true);
      if (clone && typeof clone.querySelectorAll === 'function') {
        clone.querySelectorAll(stripSel).forEach(function (n) { n.remove(); });
      }
      fbRaw = (clone && (clone.innerText || clone.textContent)) || '';
    } else if (!(typeof respEl.querySelector === 'function' && respEl.querySelector('model-thoughts, tool-call-card, remy-confirmation-card-v2'))) {
      fbRaw = respEl.innerText || '';
    }
    const fb = normText(fbRaw);
    if (!fb || /^gemini\s*(?:说|said)\s*[:：]?$/i.test(fb)) {
      return '';
    }
    // Reject Neon / Task-mode thinking or trajectory status text leaking into assistantReply
    // when no main <message-content> answer has rendered yet.
    if (/^(?:Finished\s+thinking|Thinking(?:\s+it\s+through)?[….]*|Show\s+thinking|Hide\s+thinking|思考过程|已完成思考|正在思考)(?:\s|$|[….:：])/i.test(fb)) {
      return '';
    }
    return fb;
  }

  function countContentImagesInResponse(respEl) {
    let count = 0;
    if (respEl && typeof respEl.querySelectorAll === 'function') {
      for (const im of respEl.querySelectorAll('img')) {
        if (im.closest && im.closest('generated-file')) continue;
        const src = im.currentSrc || im.src || '';
        if (!src || src.indexOf('favicon') !== -1 || src.indexOf('avatar') !== -1) continue;
        const w = im.naturalWidth || im.width || 0;
        const h = im.naturalHeight || im.height || 0;
        if (w >= 64 || h >= 64 || src.startsWith('data:image/') || src.indexOf('googleusercontent.com') !== -1) {
          count++;
        }
      }
    }
    return count;
  }

  function extractThoughtHeader(respEl) {
    if (!respEl || typeof respEl.querySelector !== 'function') return '';
    const mt = respEl.querySelector('model-thoughts');
    if (!mt) return '';
    const hdr = (typeof mt.querySelector === 'function')
      ? (mt.querySelector('button, [role="button"], .thoughts-header, .thought-header') || mt)
      : mt;
    return normText(hdr.textContent || '').slice(0, 140);
  }

  function extractToolCardsText(respEl) {
    const toolCardEls = (respEl && typeof respEl.querySelectorAll === 'function')
      ? Array.from(respEl.querySelectorAll('tool-call-card, remy-confirmation-card-v2'))
      : [];
    const cards = [];
    for (const tc of toolCardEls.slice(-6)) {
      const txt = normText(tc.textContent || '');
      if (txt) cards.push(txt.slice(0, 140));
    }
    return cards;
  }

  function collectConversationProgress(opts) {
    const exact = !!(opts && opts.exact);
    const includeTurns = exact || !!(opts && opts.includeTurns);
    const full = exact || includeTurns || !!(opts && opts.full);
    const maxPromptChars = exact ? 0 : (full ? 1200 : 400);
    const maxThoughtChars = exact ? 0 : (full ? 6000 : 1200);
    const maxAnswerChars = exact ? 0 : (full ? 12000 : 1800);

    const url = (typeof location !== 'undefined' && location.href) ? String(location.href) : '';
    const convId = extractConversationIdFromUrl(url);
    const ed = findEditor();
    const resps = getResponseContainers();
    const lastResp = resps.length ? resps[resps.length - 1] : null;
    if (exact && lastResp && typeof lastResp.scrollIntoView === 'function') {
      try { lastResp.scrollIntoView({ block: 'end' }); } catch (e) { /* ignore */ }
    }
    // The selector list can match both a wrapper and the custom element inside it, which made one
    // real prompt look like several turns. Keep only the outermost matching node of each subtree.
    const userTurnEls = getOutermostUserTurnElements();
    const userTurnCount = userTurnEls.length;
    const firstUserText = userTurnEls.length ? cleanUserTurnText(userTurnEls[0], false) : '';
    const lastUserText = userTurnEls.length ? cleanUserTurnText(userTurnEls[userTurnEls.length - 1], exact) : '';
    const title = getConversationTitle(convId, firstUserText);

    const stopVisible = isStopButtonVisible();
    const activeCardEls = getVisibleConfirmationCards(lastResp);
    const confirmationCards = activeCardEls.slice(0, 4).map(function (c) {
      return normText(c.textContent || '').slice(0, 140);
    }).filter(Boolean);
    const spinning = hasActiveToolOrThinkingSpinner(lastResp);
    const pageErr = detectComposerOrPageError(lastResp);

    const toolCardEls = (lastResp && typeof lastResp.querySelectorAll === 'function')
      ? Array.from(lastResp.querySelectorAll('tool-call-card, remy-confirmation-card-v2'))
      : [];
    const toolCards = [];
    for (const tc of toolCardEls.slice(-6)) {
      const txt = normText(tc.textContent || '');
      if (txt) toolCards.push(txt.slice(0, 140));
    }

    let thoughtHeader = '';
    if (lastResp && typeof lastResp.querySelector === 'function') {
      const mt = lastResp.querySelector('model-thoughts');
      if (mt) {
        const hdr = (typeof mt.querySelector === 'function')
          ? (mt.querySelector('button, [role="button"], .thoughts-header, .thought-header') || mt)
          : mt;
        thoughtHeader = normText(hdr.textContent || '').slice(0, 140);
      }
    }
    const thoughtFull = lastResp ? extractThinkingText(lastResp) : '';

    let answerFull = lastResp ? extractResponseMarkdown(lastResp) : '';
    if (!answerFull && lastResp) {
      answerFull = extractResponseFallbackText(lastResp);
    }

    const generatedFiles = collectGeneratedFilesInRoot(document).map(function (f) {
      return {
        index: f.index,
        filename: f.filename,
        fileType: f.fileType,
        turnIndex: f.turnIndex
      };
    });
    const lastTurnIdx = resps.length;
    const lastTurnGeneratedFiles = lastTurnIdx > 0
      ? generatedFiles.filter(function (f) { return f.turnIndex === lastTurnIdx; })
      : [];
    const generatedFilesInLastTurn = lastTurnGeneratedFiles.length;

    let hasImagesInLastTurn = 0;
    if (lastResp && typeof lastResp.querySelectorAll === 'function') {
      for (const im of lastResp.querySelectorAll('img')) {
        if (im.closest && im.closest('generated-file')) continue;
        const src = im.currentSrc || im.src || '';
        if (!src || src.indexOf('favicon') !== -1 || src.indexOf('avatar') !== -1) continue;
        const w = im.naturalWidth || im.width || 0;
        const h = im.naturalHeight || im.height || 0;
        if (w >= 64 || h >= 64 || src.startsWith('data:image/') || src.indexOf('googleusercontent.com') !== -1) {
          hasImagesInLastTurn++;
        }
      }
    }

    let phase = 'idle';
    if (pageErr && !stopVisible && activeCardEls.length === 0) {
      phase = 'error';
    } else if (activeCardEls.length > 0) {
      phase = 'waiting_approval';
    } else if (spinning && toolCardEls.length > 0 && !answerFull) {
      phase = 'tool_call';
    } else if (stopVisible || spinning) {
      phase = answerFull ? 'generating' : 'thinking';
    } else if (!ed && userTurnCount === 0 && resps.length === 0) {
      phase = 'loading';
    } else if (userTurnCount === 0 && resps.length === 0) {
      phase = 'empty';
    } else if (resps.length > 0 && (answerFull || generatedFilesInLastTurn > 0 || hasImagesInLastTurn > 0)) {
      phase = 'completed';
    } else if (userTurnCount > resps.length) {
      phase = 'waiting_response';
    }

    let turns = undefined;
    if (includeTurns) {
      turns = [];
      const totalTurns = Math.max(userTurnEls.length, resps.length);
      for (let ti = 0; ti < totalTurns; ti++) {
        const uEl = userTurnEls[ti] || null;
        const rEl = resps[ti] || null;
        const turnNo = ti + 1;
        const uPrompt = uEl ? cleanUserTurnText(uEl, true) : '';
        const tHeader = rEl ? extractThoughtHeader(rEl) : '';
        const tThought = rEl ? extractThinkingText(rEl) : '';
        let tAnswer = rEl ? extractResponseMarkdown(rEl) : '';
        if (!tAnswer && rEl) {
          tAnswer = extractResponseFallbackText(rEl);
        }
        const tFiles = generatedFiles.filter(function (f) { return f.turnIndex === turnNo; });
        const tImages = countContentImagesInResponse(rEl);
        const tToolCards = extractToolCardsText(rEl);
        const isLast = (ti === totalTurns - 1);
        const tStatus = isLast
          ? phase
          : ((tAnswer || tFiles.length > 0 || tImages > 0) ? 'completed' : 'empty');
        // A placeholder row (no prompt, no answer, no files, no images) is not a turn; counting it
        // makes the restored history repeat the prompt several times with an empty reply.
        if (!isLast && !uPrompt && !tAnswer && tFiles.length === 0 && tImages === 0 && tToolCards.length === 0) {
          continue;
        }
        turns.push({
          turnIndex: turnNo,
          userPrompt: uPrompt,
          thoughtHeader: tHeader,
          thought: tThought,
          assistantReply: tAnswer,
          generatedFiles: tFiles,
          hasImages: tImages,
          toolCards: tToolCards,
          status: tStatus
        });
      }
    }

    const resultObj = {
      ok: true,
      url: url,
      conversationId: convId,
      title: title,
      phase: phase,
      isGenerating: !!(stopVisible || spinning || activeCardEls.length > 0),
      editorReady: !!ed,
      activeModel: getActiveModelLabel(),
      thinkingLevel: getActiveThinkingLevel(),
      chatMode: getActiveChatMode(),
      userTurnCount: userTurnCount,
      responseCount: resps.length,
      stopVisible: stopVisible,
      spinning: spinning,
      netActiveStreams: netState.activeStreams,
      activeConfirmationCards: activeCardEls.length,
      confirmationCards: confirmationCards,
      toolCardsInLastTurn: toolCardEls.length,
      toolCards: toolCards,
      pageError: pageErr,
      lastUserPrompt: trimPreviewText(lastUserText, maxPromptChars, false),
      thoughtHeader: thoughtHeader,
      thoughtChars: thoughtFull.length,
      thoughtPreview: trimPreviewText(thoughtFull, maxThoughtChars, true),
      answerChars: answerFull.length,
      answerPreview: trimPreviewText(answerFull, maxAnswerChars, !full),
      generatedFiles: generatedFiles,
      generatedFilesInLastTurn: generatedFilesInLastTurn,
      lastTurnGeneratedFiles: lastTurnGeneratedFiles,
      hasImagesInLastTurn: hasImagesInLastTurn,
      localActiveTurn: activeTurn ? {
        turnId: activeTurn.turnId || '',
        cancelled: !!activeTurn.cancelled,
        promptSubmitted: !!activeTurn.promptSubmitted
      } : null,
      inspectedAt: new Date().toISOString()
    };
    if (Array.isArray(turns)) {
      resultObj.turns = turns;
    }
    return resultObj;
  }

  async function inspectDom(action) {
    const ed = findEditor();
    const picker = findModelPickerButton();
    const modeBtns = findChatModeButtons();
    const info = {
      url: location.href,
      editorFound: !!ed,
      editorTag: ed ? (ed.tagName + '.' + ed.className) : null,
      modelPickerText: getActiveModelLabel(),
      modelPickerTag: picker ? (picker.tagName + '.' + picker.className) : null,
      chatMode: getActiveChatMode(),
      hasChatBtn: !!modeBtns.chat,
      hasTaskBtn: !!modeBtns.task,
      responseCount: getResponseContainers().length,
      userTurnCount: countExistingUserTurns(),
      stopVisible: isStopButtonVisible(),
      activeCards: getVisibleConfirmationCards(getResponseContainers().slice(-1)[0] || null).length,
      spinning: hasActiveToolOrThinkingSpinner(getResponseContainers().slice(-1)[0] || null)
    };
    if (action === 'response') {
      const resps = getResponseContainers();
      const last = resps.length ? resps[resps.length - 1] : null;
      info.extractedThought = last ? extractThinkingText(last).slice(0, 600) : '';
      info.extractedMarkdown = last ? extractResponseMarkdown(last).slice(0, 600) : '';
      info.lastRespTags = last
        ? Array.from(last.querySelectorAll('*'))
            .map(function (el) { return el.tagName.toLowerCase(); })
            .filter(function (t, i, a) { return t.indexOf('-') !== -1 && a.indexOf(t) === i; })
            .slice(0, 40)
        : [];
    }
    if (action === 'mode_probe') {
      const seen = [];
      const els = document.querySelectorAll('button, a, mat-button-toggle, [role="tab"], [role="radio"], [role="button"], [tabindex="0"]');
      for (const el of els) {
        if (!isVisible(el)) continue;
        const r = el.getBoundingClientRect();
        if (r.width < 16 || r.height < 16 || r.width > 320 || r.height > 90) continue;
        const txt = normText(el.innerText || el.textContent).slice(0, 60);
        const aria = normText(el.getAttribute('aria-label') || el.getAttribute('mattooltip') || '').slice(0, 60);
        if (!txt && !aria) continue;
        seen.push({
          tag: el.tagName.toLowerCase(),
          role: el.getAttribute('role') || '',
          txt: txt,
          aria: aria,
          w: Math.round(r.width),
          h: Math.round(r.height),
          x: Math.round(r.left),
          y: Math.round(r.top)
        });
        if (seen.length >= 60) break;
      }
      info.visibleButtons = seen;
    }
    if (action === 'models' && picker) {
      dispatchRealClick(picker);
      await sleep(500);
      const overlay = document.querySelector('.cdk-overlay-container');
      info.overlayHtmlSnippet = overlay ? overlay.innerHTML.slice(0, 2500) : '';
      info.overlayText = overlay ? normText(overlay.innerText).slice(0, 600) : '';
      document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', code: 'Escape', bubbles: true }));
    }
    return info;
  }

  async function listModels() {
    const btn = findModelPickerButton();
    const current = getActiveModelLabel();
    if (!btn) {
      return { ok: false, activeModel: current, models: [], error: 'Model picker button not found on page.' };
    }
    try {
      const items = await openModelPickerMenu(btn);
      const names = items.map(function (it) { return it.label; });
      return { ok: true, activeModel: current, models: names };
    } finally {
      await closeVisibleMenus();
    }
  }

  async function switchModel(targetName) {
    const target = normText(targetName);
    const btn = findModelPickerButton();
    if (!btn) {
      return { ok: false, switched: false, activeModel: '', models: [], error: 'Model picker button not found.' };
    }
    const items = await openModelPickerMenu(btn);
    const names = items.map(function (it) { return it.label; });

    if (!items.length) {
      await closeVisibleMenus();
      return { ok: false, switched: false, activeModel: getActiveModelLabel(), models: [], error: 'No model options visible in picker.' };
    }

    const tl = target.toLowerCase();
    let best = items.find(function (it) { return it.label.toLowerCase() === tl; })
      || items.find(function (it) { return it.label.toLowerCase().indexOf(tl) !== -1; })
      || items.find(function (it) { return it.description.toLowerCase().indexOf(tl) !== -1; });

    if (!best) {
      await closeVisibleMenus();
      return {
        ok: false,
        switched: false,
        activeModel: getActiveModelLabel(),
        models: names,
        error: 'No model matching "' + target + '". Available: ' + names.join(', ')
      };
    }

    if (best.locked) {
      await closeVisibleMenus();
      return {
        ok: false,
        switched: false,
        activeModel: getActiveModelLabel(),
        models: names,
        error: 'Model "' + best.label + '" is locked on this Google account.'
      };
    }

    dispatchRealClick(best.el);
    await sleep(600);
    await closeVisibleMenus();
    const updated = getActiveModelLabel() || best.label;
    return { ok: true, switched: true, activeModel: updated, thinkingLevel: getActiveThinkingLevel(), models: names };
  }

  function findDedicatedThinkingButton() {
    const selectors = [
      'button[aria-label*="thinking" i]',
      'button[aria-label*="思考深度"]',
      'button[aria-label*="思考等级"]',
      'button[aria-label*="思考级别"]'
    ];
    for (const sel of selectors) {
      const list = document.querySelectorAll(sel);
      for (const btn of list) {
        if (isVisible(btn)) return btn;
      }
    }
    return null;
  }

  async function switchThinkingLevel(targetLevel) {
    const target = normText(targetLevel);
    const dedicatedBtn = findDedicatedThinkingButton();
    const btn = dedicatedBtn || findModelPickerButton();
    if (!btn) {
      return { ok: false, switched: false, thinkingLevel: '', levels: [], error: 'Model picker button not found.' };
    }

    let items = await openModelPickerMenu(btn);
    // If a "Thinking level" submenu trigger exists inside the model menu, click it to reveal Low/Medium/High choices
    const tlTrigger = items.find(function (it) {
      return /thinking\s*level|思考深度|思考等级|思考级别/i.test(it.label + ' ' + it.description);
    });
    if (tlTrigger) {
      const before2 = new Set(document.querySelectorAll('button, [role="menuitem"], [role="menuitemradio"], [role="option"]'));
      dispatchRealClick(tlTrigger.el);
      await sleep(450);
      const subItems = collectVisibleMenuItems(before2);
      if (subItems.length) items = subItems;
    }

    // Strictly keep only real thinking-level options; NEVER fall back to returning model names!
    const levelItems = items.filter(function (it) {
      const text = it.label + ' ' + it.description;
      return /\b(minimal|low|medium|high|max|auto)\b|(极简|低|中|高|最高|自动)/i.test(text) &&
        !/thinking\s*level|思考深度|思考等级|思考级别/i.test(it.label) &&
        !/everyday\s*help|deeper\s*analysis|code\s*&\s*complex/i.test(text);
    });
    const names = levelItems.map(function (it) { return it.label; });

    if (!levelItems.length) {
      await closeVisibleMenus();
      return {
        ok: !target,
        switched: false,
        activeModel: getActiveModelLabel(),
        thinkingLevel: getActiveThinkingLevel(),
        levels: [],
        error: 'Current Gemini Web model does not expose a separate Thinking Level menu.'
      };
    }

    if (!target) {
      await closeVisibleMenus();
      return {
        ok: true,
        switched: false,
        activeModel: getActiveModelLabel(),
        thinkingLevel: getActiveThinkingLevel(),
        levels: names
      };
    }

    const tl = target.toLowerCase();
    const aliasMap = {
      low: ['low', '低'],
      medium: ['medium', 'med', '中'],
      high: ['high', '高'],
      max: ['max', '最高'],
      minimal: ['minimal', 'min', '极简'],
      auto: ['auto', '自动']
    };
    const aliases = aliasMap[tl] || [tl];

    let best = levelItems.find(function (it) {
      const l = it.label.toLowerCase();
      return aliases.some(function (a) { return l === a; });
    }) || levelItems.find(function (it) {
      const l = (it.label + ' ' + it.description).toLowerCase();
      return aliases.some(function (a) { return l.indexOf(a) !== -1; });
    });

    if (!best) {
      await closeVisibleMenus();
      return {
        ok: false,
        switched: false,
        activeModel: getActiveModelLabel(),
        thinkingLevel: getActiveThinkingLevel(),
        levels: names,
        error: 'No thinking level matching "' + target + '". Available: ' + names.join(', ')
      };
    }

    dispatchRealClick(best.el);
    await sleep(550);
    await closeVisibleMenus();
    return {
      ok: true,
      switched: true,
      activeModel: getActiveModelLabel(),
      thinkingLevel: getActiveThinkingLevel() || best.label,
      levels: names
    };
  }

  /* --------------------------------------------------- Editor Injection */

  function clearEditor(editor) {
    editor.focus();
    const sel = window.getSelection();
    const range = document.createRange();
    range.selectNodeContents(editor);
    sel.removeAllRanges();
    sel.addRange(range);
    document.execCommand('delete', false, null);
    if ((editor.innerText || '').trim()) {
      editor.innerHTML = '<p><br></p>';
      editor.classList.add('ql-blank');
    }
    editor.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'deleteContentBackward' }));
  }

  // --- Human-paced typing -----------------------------------------------------
  // A single execCommand('insertText') of a 4000-character prompt is a timing signature no
  // human can produce, and it is one of the cheapest signals a page-side anti-automation
  // check can look at. Chunk the text into a few pieces with randomised pauses so the
  // composer's input events arrive spread over time. The total added latency is bounded
  // (a few hundred ms) so throughput is unaffected in practice.
  const TYPE_CHUNK_MIN = 40;
  const TYPE_CHUNK_MAX = 160;
  const TYPE_PAUSE_MIN_MS = 8;
  const TYPE_PAUSE_MAX_MS = 32;

  function randomInt(min, max) {
    return Math.floor(Math.random() * (max - min + 1)) + min;
  }

  function splitIntoChunks(str) {
    // Split on whitespace boundaries when possible so we do not cut a word in half, but never
    // produce more than ~40 chunks (a 50k-character prompt must not take a minute).
    //
    // Invariant: the chunks must concatenate back to exactly `str`. Every branch therefore has to
    // clear `rest` once it has been pushed, otherwise the tail is emitted twice.
    const hardCap = 40;
    const chunks = [];
    let rest = str;
    while (rest && chunks.length < hardCap) {
      const size = randomInt(TYPE_CHUNK_MIN, TYPE_CHUNK_MAX);
      if (rest.length <= size) {
        chunks.push(rest);
        rest = '';
        break;
      }
      let cut = rest.lastIndexOf(' ', size);
      if (cut < TYPE_CHUNK_MIN) cut = size;
      chunks.push(rest.slice(0, cut));
      rest = rest.slice(cut);
    }
    // Only reachable when the hard cap was hit; the remainder is typed as one final chunk.
    if (rest) chunks.push(rest);
    return chunks;
  }

  function pause(ms) {
    return new Promise(function (resolve) { setTimeout(resolve, ms); });
  }

  async function insertTextAtCursor(editor, text) {
    const str = String(text || '');
    if (!str) return;
    editor.focus();
    const beforeLen = (editor.innerText || '').trim().length;

    // Place caret at end
    const sel = window.getSelection();
    const range = document.createRange();
    range.selectNodeContents(editor);
    range.collapse(false);
    sel.removeAllRanges();
    sel.addRange(range);

    const insertChunk = async function (piece) {
      const parts = piece.split('\n');
      for (let i = 0; i < parts.length; i++) {
        if (parts[i]) {
          document.execCommand('insertText', false, parts[i]);
        }
        if (i < parts.length - 1) {
          const brOk = document.execCommand('insertLineBreak', false, null);
          if (!brOk) {
            editor.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', code: 'Enter', shiftKey: true, bubbles: true }));
          }
        }
      }
    };

    const chunks = splitIntoChunks(str);
    for (let c = 0; c < chunks.length; c++) {
      await insertChunk(chunks[c]);
      if (c < chunks.length - 1) {
        await pause(randomInt(TYPE_PAUSE_MIN_MS, TYPE_PAUSE_MAX_MS));
      }
    }

    // Unfocused/background-tab fallback: Angular/Quill reliably handles ClipboardEvent('paste') with text/plain
    const afterLen = (editor.innerText || '').trim().length;
    if (afterLen <= beforeLen) {
      try {
        const dt = new DataTransfer();
        dt.setData('text/plain', str);
        editor.dispatchEvent(new ClipboardEvent('paste', { bubbles: true, cancelable: true, clipboardData: dt }));
      } catch (e) { /* ignore */ }
    }

    // Last-resort DOM fallback if paste was also ignored
    const afterPasteLen = (editor.innerText || '').trim().length;
    if (afterPasteLen <= beforeLen) {
      editor.classList.remove('ql-blank');
      const existingEmpty = editor.children.length === 1 && editor.children[0].tagName === 'P' && !editor.children[0].textContent.trim();
      if (existingEmpty) editor.innerHTML = '';
      const lines = str.split('\n');
      for (let i = 0; i < lines.length; i++) {
        const p = document.createElement('p');
        if (lines[i]) p.textContent = lines[i];
        else p.innerHTML = '<br>';
        editor.appendChild(p);
      }
      editor.dispatchEvent(new Event('input', { bubbles: true }));
    }

    // NOTE: no extra synthetic InputEvent here. execCommand('insertText') already dispatches
    // one per chunk; adding another duplicate made the composer observably receive two input
    // events for the same text, which is itself an automation artefact.
  }

  function findMentionPopoverOption(appName) {
    const targetLower = normText(appName).toLowerCase();
    const optionSelectors = [
      '.cdk-overlay-container [role="option"]',
      '.cdk-overlay-container [role="menuitem"]',
      '.cdk-overlay-container .mat-mdc-option',
      '.cdk-overlay-container button',
      '.cdk-overlay-container li',
      '[role="listbox"] [role="option"]',
      '[role="menu"] [role="menuitem"]',
      'extensions-mention-menu [role="option"]',
      'extensions-mention-menu button',
      'extensions-mention-menu li',
      '.mention-menu-item',
      '.tool-mention-item'
    ];
    for (const sel of optionSelectors) {
      const nodes = document.querySelectorAll(sel);
      for (const el of nodes) {
        if (!isVisible(el)) continue;
        const txt = normText(el.textContent).toLowerCase();
        if (txt && txt.indexOf(targetLower) !== -1 && txt.length < 180) {
          return el;
        }
      }
    }
    return null;
  }


  /* --------------------------------------------------- Image Injection */

  function base64ToFile(imgSpec, idx) {
    const mimeType = imgSpec.mimeType || 'image/png';
    const ext = mimeType.split('/')[1] || 'png';
    const filename = imgSpec.filename || ('upload_' + idx + '.' + ext);
    const binStr = atob(imgSpec.dataBase64 || '');
    const bytes = new Uint8Array(binStr.length);
    for (let i = 0; i < binStr.length; i++) {
      bytes[i] = binStr.charCodeAt(i);
    }
    return new File([bytes], filename, { type: mimeType });
  }

  function countAttachmentPreviews() {
    const previews = document.querySelectorAll(
      'uploader-file-preview, .file-preview, .image-preview, .attachment-preview, [data-test-id="file-preview"], [data-test-id="uploaded-file"], .input-area-container img[src^="blob:"], .input-area-container img[src^="data:"]'
    );
    let count = 0;
    for (const el of previews) {
      if (isVisible(el)) count++;
    }
    // Gemini shows document/zip attachments as chip-like elements in the composer.
    // Count visible leaf nodes inside the input area whose text looks like an uploaded filename
    // (require a letter-leading extension and ignore editor/button/model-picker labels like "Gemini 2.5").
    const area = document.querySelector('input-area-v2, .input-area-container');
    if (area) {
      const leaves = area.querySelectorAll('span,div');
      for (const el of leaves) {
        if (el.children.length) continue;
        if (el.closest && el.closest('[contenteditable="true"], button, [role="button"], [role="listbox"], mat-select')) continue;
        const t = normText(el.textContent || '');
        if (/\.[a-z][a-z0-9]{0,5}$/i.test(t) && t.length <= 60 && isVisible(el)) count++;
      }
    }
    return count;
  }

  function hasUploadSpinner() {
    const area = document.querySelector('input-area-v2, .input-area-container, form') || document;
    const spinners = area.querySelectorAll('mat-progress-spinner, mat-progress-bar, [role="progressbar"], .uploading');
    for (const sp of spinners) {
      if (isVisible(sp)) return true;
    }
    return false;
  }

  async function attachImages(editor, images, turnId) {
    if (!Array.isArray(images) || !images.length) return true;
    sendBridgeEvent({ type: 'TURN_STAGE', turnId: turnId, stage: 'uploading', detail: 'Attaching ' + images.length + ' attachment(s)...' });

    const beforeCount = countAttachmentPreviews();
    const dt = new DataTransfer();
    for (let i = 0; i < images.length; i++) {
      dt.items.add(base64ToFile(images[i], i + 1));
    }
    const hasDocuments = images.some(function (im) {
      const mt = String(im.mimeType || '');
      return im.kind === 'attachment' || (!mt.startsWith('image/') && !mt.startsWith('video/'));
    });

    editor.focus();
    const pasteEvt = new ClipboardEvent('paste', {
      bubbles: true,
      cancelable: true,
      clipboardData: dt
    });
    editor.dispatchEvent(pasteEvt);

    // Wait up to 2s for preview to appear
    let appeared = false;
    const pasteDeadline = Date.now() + 2000;
    while (Date.now() < pasteDeadline) {
      if (countAttachmentPreviews() > beforeCount) {
        appeared = true;
        break;
      }
      await sleep(150);
    }

    // Fallback: <input type="file">. For documents/zip, prefer the file input
    // whose accept list actually includes that extension (Gemini has separate
    // image/* and document inputs).
    if (!appeared) {
      const fileInputs = Array.from(document.querySelectorAll('input[type="file"]'));
      const matchesAccept = function (inp) {
        if (!hasDocuments) return true;
        const accept = String(inp.getAttribute('accept') || '').toLowerCase();
        return images.every(function (im) {
          const name = String(im.filename || '');
          const dotIdx = name.lastIndexOf('.');
          const ext = dotIdx > 0 ? name.slice(dotIdx) : '';
          return !ext || accept.includes(ext.toLowerCase()) || accept.includes('*/*');
        });
      };
      const ordered = fileInputs.slice().sort(function (a, b) {
        return (matchesAccept(b) ? 1 : 0) - (matchesAccept(a) ? 1 : 0);
      });
      for (const inp of ordered) {
        try {
          inp.files = dt.files;
          inp.dispatchEvent(new Event('change', { bubbles: true }));
          appeared = true;
          break;
        } catch (e) { /* try next */ }
      }
    }

    // Wait up to 20s for previews to settle and upload spinners to finish
    const uploadDeadline = Date.now() + 20000;
    await sleep(400);
    while (Date.now() < uploadDeadline) {
      if (!hasUploadSpinner() && (countAttachmentPreviews() > beforeCount || !appeared)) {
        break;
      }
      await sleep(250);
    }
    await sleep(300);
    return appeared || countAttachmentPreviews() > beforeCount;
  }

  /* -------------------------------------------- HTML-to-Markdown Engine */

  function isIgnoredUiNode(el) {
    if (!el || el.nodeType !== Node.ELEMENT_NODE) return false;
    const tag = el.tagName.toLowerCase();
    if (tag === 'script' || tag === 'style' || tag === 'svg' || tag === 'mat-icon' || tag === 'button') return true;
    if (tag === 'remy-confirmation-card-v2' || tag === 'remy-confirmation-card' || tag === 'tool-call-card' || tag === 'model-thoughts' || tag === 'thought-chip' || tag === 'generated-file') return true;
    if (el.getAttribute('aria-hidden') === 'true') return true;
    const cls = String(el.className || '');
    if (/(copy-button|feedback|action-bar|response-footer|tts-button|visually-hidden|cdk-visually-hidden|sr-only|thoughts-header|code-block-decoration)/i.test(cls)) {
      return true;
    }
    return false;
  }

  function extractCodeBlockMarkdown(el) {
    let lang = '';
    const langEl = el.querySelector('.code-block-decoration span, .language-label, [data-test-id="code-language"]');
    if (langEl) {
      lang = normText(langEl.textContent).toLowerCase().replace(/[^a-z0-9_+-]/g, '');
    }
    const codeEl = el.querySelector('pre code, code, pre');
    if (!lang && codeEl && codeEl.className) {
      const m = String(codeEl.className).match(/language-([a-z0-9_+-]+)/i);
      if (m) lang = m[1].toLowerCase();
    }
    const raw = codeEl ? (codeEl.textContent || '') : (el.textContent || '');
    const body = raw.replace(/\r\n/g, '\n').replace(/\n+$/, '');
    return '\n```' + lang + '\n' + body + '\n```\n';
  }

  function extractTableMarkdown(tableEl) {
    const rows = Array.from(tableEl.querySelectorAll('tr'));
    if (!rows.length) return '';
    const matrix = rows.map(function (tr) {
      return Array.from(tr.querySelectorAll('th, td')).map(function (cell) {
        return domToMarkdown(cell).replace(/\n+/g, ' ').replace(/\|/g, '\\|').trim();
      });
    }).filter(function (r) { return r.length > 0; });
    if (!matrix.length) return '';
    const colCount = Math.max.apply(null, matrix.map(function (r) { return r.length; }));
    const padRow = function (r) {
      while (r.length < colCount) r.push('');
      return '| ' + r.join(' | ') + ' |';
    };
    const lines = [];
    lines.push(padRow(matrix[0]));
    lines.push('| ' + Array(colCount).fill('---').join(' | ') + ' |');
    for (let i = 1; i < matrix.length; i++) {
      lines.push(padRow(matrix[i]));
    }
    return '\n' + lines.join('\n') + '\n';
  }

  function domToMarkdown(node, listDepth) {
    if (!node) return '';
    const depth = listDepth || 0;

    if (node.nodeType === Node.TEXT_NODE) {
      return node.nodeValue || '';
    }
    if (node.nodeType !== Node.ELEMENT_NODE) return '';
    if (isIgnoredUiNode(node)) return '';

    const tag = node.tagName.toLowerCase();

    if (tag === 'code-block') {
      return extractCodeBlockMarkdown(node);
    }
    if (tag === 'pre') {
      return extractCodeBlockMarkdown(node);
    }
    if (tag === 'code') {
      const txt = (node.textContent || '').replace(/`/g, '\\`');
      return '`' + txt + '`';
    }
    if (tag === 'br') return '\n';
    if (tag === 'hr') return '\n---\n';
    if (tag === 'table') return extractTableMarkdown(node);

    if (tag === 'a') {
      const href = node.getAttribute('href') || '';
      const label = normText(childrenToMarkdown(node, depth));
      if (href && /^https?:\/\//i.test(href)) {
        return '[' + (label || href) + '](' + href + ')';
      }
      return label;
    }

    if (/^h[1-6]$/.test(tag)) {
      const lvl = Number(tag.charAt(1));
      const inner = normText(childrenToMarkdown(node, depth));
      return inner ? ('\n' + '#'.repeat(lvl) + ' ' + inner + '\n\n') : '';
    }

    if (tag === 'strong' || tag === 'b') {
      const inner = childrenToMarkdown(node, depth).trim();
      return inner ? ('**' + inner + '**') : '';
    }
    if (tag === 'em' || tag === 'i') {
      const inner = childrenToMarkdown(node, depth).trim();
      return inner ? ('*' + inner + '*') : '';
    }

    if (tag === 'blockquote') {
      const inner = childrenToMarkdown(node, depth).trim();
      if (!inner) return '';
      return '\n' + inner.split('\n').map(function (l) { return '> ' + l; }).join('\n') + '\n\n';
    }

    if (tag === 'ul' || tag === 'ol') {
      const items = Array.from(node.children).filter(function (c) {
        return c.tagName && c.tagName.toLowerCase() === 'li';
      });
      const indent = '  '.repeat(depth);
      const lines = items.map(function (li, idx) {
        const bullet = tag === 'ol' ? ((idx + 1) + '. ') : '- ';
        const inner = childrenToMarkdown(li, depth + 1).trim();
        return indent + bullet + inner;
      });
      return '\n' + lines.join('\n') + '\n';
    }

    if (tag === 'p') {
      const inner = childrenToMarkdown(node, depth).trim();
      return inner ? (inner + '\n\n') : '';
    }

    // Default container recursion
    return childrenToMarkdown(node, depth);
  }

  function childrenToMarkdown(el, depth) {
    let out = '';
    for (let i = 0; i < el.childNodes.length; i++) {
      out += domToMarkdown(el.childNodes[i], depth);
    }
    return out;
  }

  function autoExpandThoughtsIfCollapsed(container, expandedSet) {
    if (!container) return;
    const toggleBtns = container.querySelectorAll(
      'model-thoughts button[aria-expanded="false"], thought-chip button[aria-expanded="false"], button.thoughts-header-button[aria-expanded="false"], [data-test-id*="thought"] button[aria-expanded="false"], [class*="thought"] button[aria-expanded="false"], [class*="trajectory"] button[aria-expanded="false"], [class*="reasoning"] button[aria-expanded="false"]'
    );
    for (const btn of toggleBtns) {
      if (expandedSet.has(btn) || !isVisible(btn)) continue;
      expandedSet.add(btn);
      dispatchRealClick(btn);
    }
  }

  function isInsideThoughtNode(el) {
    if (!el || !el.closest) return false;
    return !!el.closest(
      'model-thoughts, thought-chip, [data-test-id*="thought"], [class*="model-thoughts"], [class*="thoughts-content"], [class*="thought-body"], remy-confirmation-card-v2'
    );
  }

  function extractThinkingText(container) {
    if (!container) return '';
    const parts = [];
    const seen = new Set();
    const ignoreLabelRe = /^(show\s*thinking|hide\s*thinking|thinking|thinking\s*it\s*through\.{0,3}|thought\s*for\s*\d+|显示思考过程|隐藏思考过程|思考过程|已思考|gemini\s*said)$/i;

    const splitThoughtSegments = function (raw) {
      let s = String(raw || '').replace(/\r\n?/g, '\n').trim();
      if (!s) return [];
      s = s.replace(/^(?:Thinking(?:\s+it\s+through)?[….]*|Finished\s+thinking|Show\s+thinking|Hide\s+thinking)\s*/i, '');
      s = s.replace(/\s*(?:Gemini\s*(?:said|说))\s*$/i, '');
      // Insert line breaks around glued MCP/tool badges (e.g. "...modulesGembridgeScanning...")
      s = s.replace(/([a-z0-9\u4e00-\u9fff.])(Gembridge)(?=[A-Z\u4e00-\u9fff]|$)/g, '$1\n[Gembridge] ');
      s = s.replace(/(^|\n)(Gembridge)([A-Z\u4e00-\u9fff])/g, '$1[Gembridge] $3');
      // Split glued English action-step transitions (e.g. "...checksTracing...")
      s = s.replace(
        /([a-z])(?=(?:Running|Scanning|Scaning|Inspecting|Tracing|Auditing|Reviewing|Investigating|Fixing|Checking|Reading|Writing|Searching|Analyzing|Testing|Verifying|Updating|Editing|Creating|Building|Compiling|Executing|Loading|Parsing|Fetching|Validating|Resolving|Debugging|Refactoring|Deploying|Pushing|Committing|Planning|Drafting|Formatting|Cleaning|Locating|Confirming|Evaluating|Comparing|Extracting|Exploring|Mapping|Summarizing|Applying|Patching|Reloading)\b)/g,
        '$1\n'
      );
      return s.split('\n');
    };

    const pushLine = function (raw) {
      for (const seg of splitThoughtSegments(raw)) {
        const txt = normText(seg).replace(/^\[Gembridge\]\s*$/, '').trim();
        if (!txt || txt.length < 3 || txt.length > 320 || ignoreLabelRe.test(txt)) continue;
        if (seen.has(txt)) continue;
        seen.add(txt);
        parts.push(txt);
      }
    };

    // 1) Read expanded thoughts body inside model-thoughts / reasoning blocks
    const bodyNodes = container.querySelectorAll(
      'model-thoughts .thoughts-content, model-thoughts .markdown, model-thoughts .thought-body, model-thoughts p, [data-test-id="thoughts-content"], [class*="trajectory"] p, [class*="reasoning"] p, [class*="step-detail"]'
    );
    for (const el of bodyNodes) {
      if (el.closest('button') || el.closest('message-content')) continue;
      pushLine(el.textContent);
    }

    // 2) Read Task-mode trajectory & step list appearing BEFORE message-content
    // (e.g. "Explained the definition...", "Translating your query...", "Google Search", "Complete")
    const firstMsg = container.querySelector('message-content, .model-response-text');
    const preAnswerNodes = container.querySelectorAll(
      'button, [role="button"], li, p, span, div'
    );
    for (const el of preAnswerNodes) {
      if (!isVisible(el)) continue;
      if (firstMsg && (el === firstMsg || firstMsg.contains(el) || el.contains(firstMsg))) continue;
      if (firstMsg && (el.compareDocumentPosition(firstMsg) & Node.DOCUMENT_POSITION_FOLLOWING) === 0) continue;
      if (el.closest('remy-confirmation-card-v2, .response-footer, source-footnote, sources-carousel, .action-bar, .feedback')) continue;
      // Only read leaf-ish text nodes (no nested block children) so we capture each step as a clean separate line
      if (el.querySelector('div, p, li, ul, ol, section, article, button')) continue;
      const clone = el.cloneNode(true);
      clone.querySelectorAll('mat-icon, svg').forEach(function (n) { n.remove(); });
      pushLine(clone.textContent);
    }

    return parts.join('\n').trim();
  }

  function extractResponseMarkdown(container) {
    if (!container) return '';

    // Strictly extract ONLY from main answer containers (message-content / .model-response-text),
    // NEVER from Task-mode trajectory / thought blocks above the answer!
    const collectNonNested = function (nodes) {
      const list = Array.from(nodes).filter(function (el) {
        if (!el.isConnected || isInsideThoughtNode(el)) return false;
        // Background/occluded Chromium windows can report a zero-size bounding rect
        // even when answer text is present. Check CSS visibility instead of geometry.
        for (let cur = el; cur && cur !== container.parentElement; cur = cur.parentElement) {
          const style = window.getComputedStyle(cur);
          if (!style || style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0' ||
              cur.hidden || cur.getAttribute('aria-hidden') === 'true') return false;
        }
        return true;
      });
      return list.filter(function (el) {
        return !list.some(function (other) { return other !== el && other.contains(el); });
      });
    };

    const roots = collectNonNested(container.querySelectorAll('message-content, .model-response-text'));
    if (!roots.length) {
      return '';
    }

    let md = roots
      .map(function (r) { return domToMarkdown(r, 0).trim(); })
      .filter(Boolean)
      .join('\n\n');

    // Append any Google Search source/citation chips located outside .markdown inside the response container
    const linksInMd = new Set();
    const linkRe = /https?:\/\/[^\s)]+/g;
    let m;
    while ((m = linkRe.exec(md)) !== null) linksInMd.add(m[0]);

    const extraSources = [];
    const sourceLinks = container.querySelectorAll(
      'source-footnote a[href^="http"], sources-carousel a[href^="http"], .citation-chip a[href^="http"], [data-test-id*="source"] a[href^="http"]'
    );
    for (const a of sourceLinks) {
      const href = a.getAttribute('href');
      if (!href || linksInMd.has(href)) continue;
      linksInMd.add(href);
      const title = normText(a.textContent) || href;
      extraSources.push('- [' + title + '](' + href + ')');
    }
    if (extraSources.length) {
      md = md.trimEnd() + '\n\n**Sources:**\n' + extraSources.join('\n');
    }

    return md.replace(/\n{3,}/g, '\n\n').trim();
  }

  /* ----------------------------------------------- Image Output Capture */

  async function captureResponseImages(container, minPx) {
    if (!container) return [];
    // Wait briefly if generated images are still finishing decode
    const waitDeadline = Date.now() + 4000;
    while (Date.now() < waitDeadline) {
      const pending = Array.from(container.querySelectorAll('img')).some(function (im) {
        const s = im.currentSrc || im.src || '';
        return s && s.indexOf('favicon') === -1 && (!im.complete || im.naturalWidth === 0);
      });
      if (!pending) break;
      await sleep(250);
    }
    const threshold = Number(minPx) || 128;
    const imgs = Array.from(container.querySelectorAll('img'));
    const seenSrc = new Set();
    const captured = [];

    for (const img of imgs) {
      if (img.closest && img.closest('generated-file')) continue;
      const src = img.currentSrc || img.src || '';
      if (!src || seenSrc.has(src)) continue;
      if (src.indexOf('favicon') !== -1 || src.indexOf('avatar') !== -1) continue;
      const w = img.naturalWidth || img.width || 0;
      const h = img.naturalHeight || img.height || 0;
      if (w < threshold || h < threshold) continue;
      seenSrc.add(src);

      try {
        if (src.startsWith('data:image/')) {
          const parts = src.split(',');
          const mimeMatch = parts[0].match(/data:([^;]+);base64/);
          captured.push({
            mimeType: mimeMatch ? mimeMatch[1] : 'image/png',
            dataBase64: parts[1] || '',
            alt: img.alt || 'Generated image'
          });
          continue;
        }
        // Ask Service Worker to fetch with credentials + host_permissions (avoids page CORS)
        const resp = await new Promise(function (resolve) {
          chrome.runtime.sendMessage({ type: 'BRIDGE_FETCH_IMAGE', url: src }, function (r) {
            if (chrome.runtime.lastError) resolve({ ok: false, error: chrome.runtime.lastError.message });
            else resolve(r || { ok: false });
          });
        });
        if (resp && resp.ok && resp.data && resp.data.dataBase64) {
          captured.push({
            mimeType: resp.data.mimeType || 'image/png',
            dataBase64: resp.data.dataBase64,
            alt: img.alt || 'Generated image'
          });
        }
      } catch (e) { /* skip broken image */ }
    }
    return captured;
  }

  /* -------------------------------------------- Generated File Capture */

  let nextGeneratedFileSeq = 1;

  function isDomNodeVisibleCss(el) {
    if (!el || !el.isConnected) return false;
    if (typeof window === 'undefined' || typeof window.getComputedStyle !== 'function') return true;
    for (let cur = el; cur && cur !== document.body && cur !== document.documentElement; cur = cur.parentElement) {
      const style = window.getComputedStyle(cur);
      if (!style || style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0' ||
          cur.hidden || cur.getAttribute('aria-hidden') === 'true') {
        return false;
      }
    }
    return true;
  }

  // Extension reloads reset the in-page counter while data-gwb-file-id
  // attributes survive on the DOM, so number ids per page load session.
  const GENERATED_FILE_ID_NS = Date.now().toString(36).slice(-4);

  function ensureGeneratedFileId(el, prefix) {
    const want = (prefix || 'gwb_gf_') + GENERATED_FILE_ID_NS + '_';
    let id = el.getAttribute('data-gwb-file-id');
    // Re-tag when the id was minted by a previous extension session, otherwise
    // stale ids collide with fresh ones after an extension reload.
    if (!id || id.indexOf(want) !== 0) {
      id = want + (nextGeneratedFileSeq++);
      el.setAttribute('data-gwb-file-id', id);
    }
    return id;
  }

  function extractGeneratedFileMeta(el) {
    const tag = (el.tagName || '').toLowerCase();
    if (tag === 'generated-file') {
      const nameEl = el.querySelector('.file-name-lr');
      const typeEl = el.querySelector('.file-type-lr');
      const title = (nameEl && nameEl.getAttribute('title')) ? normText(nameEl.getAttribute('title')) : '';
      const nameText = normText(nameEl ? nameEl.textContent : '');
      const typeText = normText(typeEl ? typeEl.textContent : '');
      let filename = title;
      if (!filename && nameText) {
        filename = (typeText && nameText.toLowerCase().indexOf('.' + typeText.toLowerCase()) === -1)
          ? (nameText + '.' + typeText.toLowerCase())
          : nameText;
      }
      return {
        kind: 'generated-file',
        filename: filename || 'gemini_file',
        fileType: typeText || '',
        href: ''
      };
    }
    const href = el.getAttribute('href') || '';
    const dl = el.getAttribute('download') || '';
    const label = normText(el.textContent || '');
    let filename = dl || '';
    if (!filename && href) {
      try {
        const u = new URL(href, location.origin);
        filename = u.searchParams.get('filename') || '';
      } catch (e) { /* ignore */ }
    }
    if (!filename && label && /\.[a-z0-9]{1,8}$/i.test(label)) {
      filename = label;
    }
    return {
      kind: 'anchor',
      filename: filename || 'gemini_file',
      fileType: '',
      href: href
    };
  }

  // Canvas / inline-preview artifacts: rendered in a panel whose only download
  // path is the "导出" (Export) menu. These never appear as <generated-file>
  // cards or plain download anchors, so they need their own collector.
  function extractCanvasFileMeta(el) {
    let filename = '';
    const tc = el.querySelector('.title-container');
    if (tc) {
      // The panel header bundles the file title together with the "导出"
      // button and its menu labels; keep only the leading title text.
      for (const n of tc.childNodes) {
        if (n.nodeType !== 1) continue;
        const t = normText(n.textContent || '');
        if (!t) continue;
        if (/导出|Export|云端硬盘|Google Drive/i.test(t)) continue;
        filename = t;
        break;
      }
    }
    if (!filename) {
      const titleEl = el.querySelector('.title-container .title, .title-container [class*="title" i], .file-title');
      if (titleEl) filename = normText(titleEl.textContent || '');
    }
    if (!filename) {
      const attrEl = el.querySelector('[title]');
      if (attrEl) filename = normText(attrEl.getAttribute('title') || '');
    }
    if (!filename) filename = normText(el.getAttribute('title') || '');
    if (!filename) {
      const lines = String(el.innerText || '').split(/\r?\n/).map(normText).filter(Boolean);
      for (let i = 0; i < lines.length && i < 6; i++) {
        if (/\.(txt|md|mdx|csv|json|xml|yaml|yml|html|css|js|ts|tsx|jsx|py|go|rs|java|c|cpp|h|sh|sql|zip|tar|gz|pdf|docx?|xlsx?|pptx?|png|jpe?g|webp|gif|svg|mp4|mp3|wav)$/i.test(lines[i])) {
          filename = lines[i];
          break;
        }
      }
    }
    return {
      kind: 'canvas-file',
      filename: filename || 'gemini_canvas_file',
      fileType: '',
      href: ''
    };
  }

  function collectCanvasFilesInRoot(rootEl, opts) {
    if (!rootEl || typeof rootEl.querySelectorAll !== 'function') return [];
    // The panel body stays display:none until the preview is expanded, yet the
    // artifact and its export control already exist. Honour includeCollapsed
    // here as well so an unexpanded Canvas is still downloadable.
    const includeCollapsed = !!(opts && opts.includeCollapsed);
    const allResps = getResponseContainers();
    const seenEls = new Set();
    const items = [];
    const hosts = [];
    const inlinePreviews = rootEl.querySelectorAll('inline-preview, immersive-entry-chip');
    for (const el of inlinePreviews) {
      const container = el.closest ? el.closest('.attachment-container') : null;
      if (container && seenEls.has(container)) continue;
      const host = container || el;
      if (seenEls.has(host)) continue;
      if (isInsideThoughtNode(host)) continue;
      if (!includeCollapsed && !isDomNodeVisibleCss(host)) continue;
      // Only treat as Canvas when the panel exposes an export control.
      const exportBtn = host.querySelector('button[aria-label*="导出"], button[aria-label*="Export" i]');
      if (!exportBtn) continue;
      seenEls.add(host);
      hosts.push(host);
    }
    for (const host of hosts) {
      const meta = extractCanvasFileMeta(host);
      const resp = host.closest ? host.closest('model-response') : null;
      const turnIndex = resp ? (allResps.indexOf(resp) + 1) : 0;
      items.push({
        id: ensureGeneratedFileId(host, 'gwb_cv_'),
        index: items.length + 1,
        kind: meta.kind,
        filename: meta.filename,
        fileType: meta.fileType,
        href: meta.href,
        turnIndex: turnIndex
      });
    }
    return items;
  }

  function collectGeneratedFilesInRoot(rootEl, opts) {
    if (!rootEl || typeof rootEl.querySelectorAll !== 'function') return [];
    // Gemini collapses earlier turns behind `display:none`. Their file cards are
    // still real artifacts, so allow opting in; the default stays strict to
    // avoid picking up hidden template/ghost nodes.
    const includeCollapsed = !!(opts && opts.includeCollapsed);
    const allResps = getResponseContainers();
    const seenEls = new Set();
    const items = [];

    const pushCandidate = function (el) {
      if (!el || seenEls.has(el)) return;
      if (isInsideThoughtNode(el)) return;
      if (!includeCollapsed && !isDomNodeVisibleCss(el)) return;
      seenEls.add(el);
      const meta = extractGeneratedFileMeta(el);
      const resp = el.closest ? el.closest('model-response') : null;
      const turnIndex = resp ? (allResps.indexOf(resp) + 1) : 0;
      items.push({
        id: ensureGeneratedFileId(el),
        index: items.length + 1,
        kind: meta.kind,
        filename: meta.filename,
        fileType: meta.fileType,
        href: meta.href,
        turnIndex: turnIndex
      });
    };

    const gfNodes = rootEl.querySelectorAll('generated-file');
    for (const gf of gfNodes) {
      pushCandidate(gf);
    }

    const anchorNodes = rootEl.querySelectorAll(
      'a[download], a[href^="blob:"], a[href*="contribution.usercontent.google.com/download"]'
    );
    for (const a of anchorNodes) {
      if (a.closest && a.closest('generated-file, source-footnote, sources-carousel, .citation-chip, [data-test-id*="source"]')) {
        continue;
      }
      if (rootEl === document && a.closest && !a.closest('model-response, .response-container, message-content')) {
        continue;
      }
      pushCandidate(a);
    }

    for (const cv of collectCanvasFilesInRoot(rootEl, opts)) {
      items.push(cv);
    }
    // Canvas and card collectors number independently; renumber the merged
    // list so /download <index> is unambiguous.
    items.sort(function (a, b) {
      if (a.turnIndex !== b.turnIndex) return a.turnIndex - b.turnIndex;
      return a.index - b.index;
    });
    for (let i = 0; i < items.length; i++) {
      items[i].index = i + 1;
    }

    return items;
  }

  function resolveGeneratedFilesForSelector(selector, opts) {
    const items = collectGeneratedFilesInRoot(document, opts);
    if (!items.length) return [];
    const sel = selector || { mode: 'latest' };
    const mode = String(sel.mode || 'latest').toLowerCase();

    if (mode === 'all') {
      return items;
    }
    if (mode === 'index') {
      const idx = Number(sel.index);
      return items.filter(function (it) { return it.index === idx; });
    }
    if (mode === 'name') {
      const q = String(sel.query || '').trim().toLowerCase();
      if (!q) return [];
      const exact = items.filter(function (it) { return it.filename.toLowerCase() === q; });
      if (exact.length) return [exact[exact.length - 1]];
      const partial = items.filter(function (it) { return it.filename.toLowerCase().indexOf(q) !== -1; });
      return partial.length ? [partial[partial.length - 1]] : [];
    }
    // Default: 'latest' -> all generated files in the latest turn containing generated files
    let maxTurn = 0;
    for (const it of items) {
      if (it.turnIndex > maxTurn) maxTurn = it.turnIndex;
    }
    if (maxTurn > 0) {
      return items.filter(function (it) { return it.turnIndex === maxTurn; });
    }
    return [items[items.length - 1]];
  }

  async function captureResponseFiles(container, turnId) {
    const targets = collectGeneratedFilesInRoot(container);
    if (!targets.length) return { ok: true, count: 0 };
    try {
      const resp = await new Promise(function (resolve) {
        chrome.runtime.sendMessage(
          { type: 'BRIDGE_CAPTURE_GENERATED_FILES', turnId: turnId, targets: targets },
          function (r) {
            if (chrome.runtime.lastError) resolve({ ok: false, error: chrome.runtime.lastError.message });
            else resolve(r || { ok: false });
          }
        );
      });
      return resp || { ok: false };
    } catch (e) {
      return { ok: false, error: String(e && e.message || e) };
    }
  }

  /* --------------------------------------------------- New Chat Helper */

  function clickAllConversationsExpandIfCollapsed() {
    const candidates = document.querySelectorAll('button, [role="button"], a, div, span');
    for (const el of candidates) {
      if (!isVisible(el)) continue;
      const r = el.getBoundingClientRect();
      // Left sidebar region (x < 360px), compact header row like "All >"
      if (r.left > 340 || r.width < 20 || r.width > 260 || r.height < 16 || r.height > 56) continue;
      const clone = el.cloneNode(true);
      if (clone.querySelectorAll) clone.querySelectorAll('mat-icon, svg').forEach(function (n) { n.remove(); });
      const txt = normText(clone.textContent).toLowerCase();
      if (txt === 'all' || txt === 'all chats' || txt === 'recent' || txt === '全部' || txt === '最近') {
        const target = el.closest('button, [role="button"], a') || el;
        dispatchRealClick(target);
        return true;
      }
    }
    return false;
  }

  function isSidebarLikelyCollapsed(menuBtn) {
    if (menuBtn && typeof menuBtn.getAttribute === 'function') {
      const exp = menuBtn.getAttribute('aria-expanded');
      if (exp === 'false') return true;
      if (exp === 'true') return false;
    }
    const navEl = document.querySelector('conversations-list, side-navigation-content, .conversation-items-container');
    return !(navEl && isVisible(navEl));
  }

  async function listConversations() {
    const collect = function () {
      const items = [];
      const seenIds = new Set();
      const seenTitles = new Set();
      const curPath = location.pathname.replace(/\/+$/, '');

      // 1) Standard <a href="/app/<id>"> links
      const links = document.querySelectorAll('a[href*="/app/"]');
      for (const a of links) {
        const href = a.getAttribute('href') || '';
        const m = href.match(/\/app\/([a-zA-Z0-9_-]{6,})/);
        if (!m) continue;
        const id = m[1];
        if (id === 'settings' || id === 'usage' || id === 'download') continue;
        const clone = a.cloneNode(true);
        clone.querySelectorAll('mat-icon, svg').forEach(function (n) { n.remove(); });
        const title = normText(clone.textContent);
        if (!isVisible(a) || !title) continue;
        if (seenIds.has(id)) continue;
        seenIds.add(id);
        seenTitles.add(title.toLowerCase());
        const acctPrefix = (location.pathname.match(/^\/u\/\d+/) || [''])[0];
        const fullUrl = new URL(acctPrefix + '/app/' + id, location.origin).href;
        items.push({
          id: id,
          title: title.slice(0, 80),
          url: fullUrl,
          active: curPath.endsWith('/app/' + id)
        });
        if (items.length >= 25) break;
      }

      // 2) Always supplement with non-<a> sidebar conversation rows (deduped by id & title).
      if (items.length < 25) {
        const rows = document.querySelectorAll(
          '[data-test-id="conversation"], .conversation, conversations-list [role="button"], conversations-list [role="listitem"], side-navigation-content [role="listitem"], .conversation-items-container [role="button"], .conversation-items-container a'
        );
        for (const row of rows) {
          if (!isVisible(row)) continue;
          const r = row.getBoundingClientRect();
          if (r.left > 360 || r.height < 18 || r.height > 80) continue;
          const clone = row.cloneNode(true);
          clone.querySelectorAll('mat-icon, svg, button').forEach(function (n) { n.remove(); });
          const title = normText(clone.textContent);
          if (!title || title.length < 2 || /^(all|new chat|library|images|scheduled|students|more|notebooks|new notebook)$/i.test(title)) {
            continue;
          }
          const a = (row.matches && row.matches('a[href*="/app/"]')) ? row : (row.querySelector && row.querySelector('a[href*="/app/"]'));
          const href = a ? (a.getAttribute('href') || '') : '';
          const m = href.match(/\/app\/([a-zA-Z0-9_-]{6,})/);
          const id = m ? m[1] : ('row_' + items.length);
          const normKey = title.toLowerCase();
          if (seenIds.has(id) || seenTitles.has(normKey)) continue;
          seenIds.add(id);
          seenTitles.add(normKey);
          const acctPrefix2 = (location.pathname.match(/^\/u\/\d+/) || [''])[0];
          const fullUrl = m ? new URL(acctPrefix2 + '/app/' + m[1], location.origin).href : '';
          items.push({
            id: id,
            title: title.slice(0, 80),
            url: fullUrl,
            active: !!(m && curPath.endsWith('/app/' + m[1])) || /selected|active/i.test(String(row.className || ''))
          });
          if (items.length >= 25) break;
        }
      }
      return items;
    };

    let items = collect();
    // When only 0 or 1 item (typically just the currently open chat) is visible,
    // the sidebar or "All >" section is likely collapsed — expand and re-collect.
    if (items.length <= 1) {
      if (clickAllConversationsExpandIfCollapsed()) {
        await sleep(600);
        const expandedItems = collect();
        if (expandedItems.length > items.length) items = expandedItems;
      }
    }
    if (items.length <= 1) {
      const menuBtn = document.querySelector(
        '[data-test-id="side-nav-menu-button"], button[aria-label*="Main menu" i], button[aria-label*="主菜单"], button[aria-label*="展开菜单"], button[aria-label*="Toggle navigation" i]'
      );
      if (menuBtn && isVisible(menuBtn) && isSidebarLikelyCollapsed(menuBtn)) {
        dispatchRealClick(menuBtn);
        await sleep(500);
        const afterMenu = collect();
        if (afterMenu.length > items.length) items = afterMenu;
        if (items.length <= 1 && clickAllConversationsExpandIfCollapsed()) {
          await sleep(600);
          const afterAll = collect();
          if (afterAll.length > items.length) items = afterAll;
        }
      }
    }
    return { ok: true, items: items, currentUrl: location.href };
  }

  async function openConversationByClick(titleToMatch) {
    const want = normText(titleToMatch).toLowerCase();
    if (!want) return { ok: false, error: 'Empty conversation title.' };
    const prevUrl = location.href;
    const prevConvId = extractConversationIdFromUrl(prevUrl);
    const findRow = function () {
      const rows = document.querySelectorAll(
        'a[href*="/app/"], [data-test-id="conversation"], .conversation, conversations-list [role="button"], conversations-list [role="listitem"], side-navigation-content [role="listitem"]'
      );
      let partialMatch = null;
      for (const row of rows) {
        if (!isVisible(row)) continue;
        const clone = row.cloneNode(true);
        clone.querySelectorAll('mat-icon, svg, button').forEach(function (n) { n.remove(); });
        const t = normText(clone.textContent).toLowerCase();
        if (t === want) return row;
        if (!partialMatch && t.indexOf(want) !== -1) partialMatch = row;
      }
      return partialMatch;
    };
    let row = findRow();
    if (!row && clickAllConversationsExpandIfCollapsed()) {
      await sleep(550);
      row = findRow();
    }
    if (!row) return { ok: false, error: 'Conversation row not found in sidebar.' };
    dispatchRealClick(row);
    const navDeadline = Date.now() + 4500;
    while (Date.now() < navDeadline) {
      await sleep(150);
      if (location.href !== prevUrl) break;
    }
    await sleep(300);
    return { ok: true, url: location.href, previousUrl: prevUrl, previousConvId: prevConvId };
  }

  async function openNewChat(noHardReload) {
    const currentEditor = findEditor();
    const appPath = location.pathname.replace(/^\/u\/\d+/, '');
    if (/^\/app\/?$/.test(appPath) && currentEditor &&
        countExistingUserTurns() === 0 && !normText(currentEditor.innerText || '')) {
      return noHardReload ? true : { ok: true, url: location.href };
    }
    const selectors = [
      '[data-test-id="new-chat-button"]',
      'a[aria-label*="New chat" i]',
      'button[aria-label*="New chat" i]',
      'a[aria-label*="新对话"]',
      'button[aria-label*="新对话"]',
      'a[aria-label*="发起新对话"]',
      'side-nav-action-button a[href="/app"]'
    ];
    let clicked = false;
    for (const sel of selectors) {
      const el = document.querySelector(sel);
      if (el && isVisible(el)) {
        dispatchRealClick(el);
        clicked = true;
        break;
      }
    }
    if (!clicked) {
      return noHardReload ? false : { ok: false, error: 'New chat button not found.' };
    }

    // Wait up to 6s for composer to be ready and old turns cleared
    const deadline = Date.now() + 6000;
    let ready = false;
    while (Date.now() < deadline) {
      await sleep(200);
      const ed = findEditor();
      if (ed && countExistingUserTurns() === 0) {
        ready = true;
        break;
      }
    }
    return noHardReload ? ready : { ok: ready, url: location.href, error: ready ? '' : 'New chat is not ready.' };
  }

  /* ------------------------------------------------ Main Turn Execution */

  function computeMarkdownDelta(prevText, nextText) {
    if (!nextText || nextText === prevText) return '';
    if (!prevText) return nextText;
    if (nextText.startsWith(prevText)) {
      return nextText.slice(prevText.length);
    }
    // Handle Angular streaming reflow (e.g. "多场景" retroactively wrapped into "**多场景应用**")
    // Search near the previous plain-text offset (NOT lastIndexOf over the whole document!)
    // so repeated phrases or closing code fences never skip intermediate paragraphs.
    const plainLast = prevText.replace(/\*\*/g, '');
    const tail = plainLast.slice(-16);
    const plainMd = nextText.replace(/\*\*/g, '');
    const searchFrom = Math.max(0, plainLast.length - 48);
    const tailIdx = tail.length >= 2 ? plainMd.indexOf(tail, searchFrom) : -1;
    if (tailIdx !== -1) {
      const targetPlainLen = tailIdx + tail.length;
      let seenPlain = 0;
      let cut = 0;
      while (cut < nextText.length && seenPlain < targetPlainLen) {
        if (nextText[cut] === '*' && nextText[cut + 1] === '*') {
          cut += 2;
          continue;
        }
        cut++;
        seenPlain++;
      }
      return nextText.slice(cut);
    }
    let p = 0;
    const maxP = Math.min(prevText.length, nextText.length);
    while (p < maxP && prevText.charCodeAt(p) === nextText.charCodeAt(p)) p++;
    return nextText.slice(p);
  }

  async function runTurn(payload) {
    const turnId = payload.turnId;
    const text = payload.text || '';
    const images = Array.isArray(payload.images) ? payload.images : [];
    const prefixConfig = payload.prefixConfig || null;
    const settleMs = Number(payload.settleMs) || 1000;
    const timeoutMs = (Number(payload.turnTimeoutS) || 600) * 1000;
    const minCapturePx = Number(payload.minCapturePx) || 128;

    if (activeTurn) {
      activeTurn.cancel('Turn cancelled by newer request');
    }

    const turnState = {
      turnId: turnId,
      cancelled: false,
      terminalEmitted: false,
      promptSubmitted: false,
      editor: null,
      cleanup: null,
      emitError: function (code, error) {
        if (this.terminalEmitted) return;
        this.terminalEmitted = true;
        sendBridgeEvent({
          type: 'TURN_ERROR',
          turnId: this.turnId,
          code: code || 'turn_error',
          error: String(error || 'Unknown error')
        });
      },
      cancel: function (reason) {
        if (this.cancelled) return;
        this.cancelled = true;
        if (!this.promptSubmitted && this.editor) {
          try { clearEditor(this.editor); } catch (e) {}
        }
        if (this.cleanup) {
          try { this.cleanup(); } catch (e) {}
        }
        this.emitError('interrupted', reason || 'Interrupted by user');
      }
    };
    activeTurn = turnState;

    // Hard stop on a risk-control page. Every prompt sent from an already-challenged session
    // is what escalates a soft CAPTCHA into an account action, so refuse locally instead of
    // typing into a page whose composer no longer exists.
    const riskAtStart = detectRiskControlPage();
    if (riskAtStart) {
      turnState.emitError(riskAtStart.code, riskAtStart.error);
      return;
    }

    try {
      if (payload.newChat) {
        await openNewChat();
        if (turnState.cancelled) return;
        await sleep(500);
        if (turnState.cancelled) return;
      }

      const editor = findEditor();
      if (!editor) {
        if (!turnState.cancelled) {
          turnState.emitError(
            'no_editor',
            'Could not find Gemini composer editor on page. Ensure you are signed into https://gemini.google.com/app.'
          );
        }
        return;
      }
      turnState.editor = editor;
      if (turnState.cancelled) return;

      const existingResponses = getResponseContainers();
      const beforeRespCount = existingResponses.length;
      const lastBeforeResp = beforeRespCount ? existingResponses[beforeRespCount - 1] : null;
      const beforeAnswerText = substantiveAnswerText(lastBeforeResp);
      const existingUserTurns = countExistingUserTurns();

      // Permanently weld fresh chats to Task mode before sending the first prompt
      if (existingUserTurns === 0) {
        const curMode = getActiveChatMode().toLowerCase();
        if (curMode !== 'task') {
          let modeBtns = findChatModeButtons();
          let modeEl = modeBtns.task;
          const appPathNow = location.pathname.replace(/^\/u\/\d+/, '');
          if (!modeEl && /^\/app\/?$/.test(appPathNow)) {
            const deadline = Date.now() + 2500;
            while (Date.now() < deadline && !turnState.cancelled) {
              await sleep(150);
              modeBtns = findChatModeButtons();
              if (modeBtns.task) { modeEl = modeBtns.task; break; }
            }
          }
          if (modeEl && !turnState.cancelled && getActiveChatMode().toLowerCase() !== 'task') {
            dispatchRealClick(modeEl);
            await sleep(260);
          }
        }
      }
      if (turnState.cancelled) return;

      // 1) Attach outbound images (if any)
      if (images.length) {
        await attachImages(editor, images, turnId);
        if (turnState.cancelled) return;
      }

      // 2) Clear the editor, then prepend the user's free-form extra prefix.
      // The MCP "@AppName" chip injection is gone: local-shell-mcp is no longer
      // supported, so there is no app to mention.
      if (turnState.cancelled) return;
      clearEditor(editor);
      if (prefixConfig && prefixConfig.apply && prefixConfig.extra_prefix) {
        const applyExtra = prefixConfig.extra_prefix_scope === 'always' || existingUserTurns === 0;
        if (applyExtra) {
          await insertTextAtCursor(editor, prefixConfig.extra_prefix + '\n');
          if (turnState.cancelled) return;
        }
      }

      // 3) Insert user prompt text
      if (turnState.cancelled) {
        try { clearEditor(editor); } catch (e) {}
        return;
      }
      if (text) {
        await insertTextAtCursor(editor, text);
      }
      if (turnState.cancelled) {
        try { clearEditor(editor); } catch (e) {}
        return;
      }

      if (text && !(editor.innerText || '').trim()) {
        turnState.emitError('input_failed', 'Could not enter the prompt into the Gemini composer.');
        return;
      }

      await sleep(60);
      if (turnState.cancelled) {
        try { clearEditor(editor); } catch (e) {}
        return;
      }
      sendBridgeEvent({ type: 'TURN_STAGE', turnId: turnId, stage: 'sending' });

      // 4) Click Send (or fallback Enter)
      // Reset per-turn network stream state BEFORE submitting so fast responses
      // arriving during the submit-ack window are never wiped out.
      resetTurnNetState();
      let sent = false;
      const sendDeadline = Date.now() + 5000;
      while (Date.now() < sendDeadline) {
        if (turnState.cancelled) {
          try { clearEditor(editor); } catch (e) {}
          return;
        }
        const sendBtn = findSendButton();
        if (sendBtn) {
          if (turnState.cancelled) {
            try { clearEditor(editor); } catch (e) {}
            return;
          }
          turnState.promptSubmitted = true;
          dispatchRealClick(sendBtn);
          sent = true;
          break;
        }
        await sleep(150);
      }
      if (turnState.cancelled) {
        if (!turnState.promptSubmitted) {
          try { clearEditor(editor); } catch (e) {}
        }
        return;
      }
      // Submit acknowledgment is intentionally best-effort: Gemini's DOM around the
      // composer/response containers changes across releases, so a strict 6s check on
      // these signals used to produce false send_failed errors while the page had in
      // fact accepted the prompt and started generating. We now watch more signals
      // (composer cleared, response text growing, user turn added) over a longer
      // window, and on timeout we let streaming proceed instead of aborting early.
      const composerText = function () { return normText(editor.innerText || editor.textContent || ''); };
      const submittedText = normText(text || '');
      let composerCleared = false;
      if (submittedText) {
        try {
          const afterSubmit = composerText();
          if (!afterSubmit || (submittedText.indexOf(afterSubmit) === -1 && afterSubmit.indexOf(submittedText) === -1)) {
            composerCleared = true;
          }
        } catch (e) { /* ignore */ }
      }
      const hasAck = function () {
        if (isStopButtonVisible()) return true;
        if (netState.streamHasPayload || netState.activeStreams > 0) return true;
        if (getResponseContainers().length > beforeRespCount) return true;
        if (countExistingUserTurns() > existingUserTurns) return true;
        if (composerCleared) return true;
        try {
          const t = composerText();
          if (!t || (submittedText && submittedText.indexOf(t) === -1 && t.indexOf(submittedText) === -1)) return true;
        } catch (e) { /* ignore */ }
        return false;
      };
      if (!sent) {
        turnState.promptSubmitted = true;
        editor.focus();
        editor.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', code: 'Enter', bubbles: true }));
        await sleep(800);
        if (turnState.cancelled) return;
        // Give slower/minimized windows more time; only hard-fail if nothing at all changed.
        const fallbackDeadline = Date.now() + 6000;
        while (Date.now() < fallbackDeadline && !turnState.cancelled && !hasAck()) {
          await sleep(250);
        }
        if (turnState.cancelled) return;
        if (!hasAck()) {
          turnState.emitError(
            'send_failed',
            'Could not submit prompt (Send button stayed disabled — please restore the Gemini browser window from minimized/hidden state).'
          );
          return;
        }
      } else {
        // A visible button click does not always mean Angular accepted the submit;
        // wait briefly for the page to acknowledge the new turn before streaming.
        const ackDeadline = Date.now() + 12000;
        while (Date.now() < ackDeadline && !turnState.cancelled && !hasAck()) {
          await sleep(250);
        }
        if (turnState.cancelled) return;
        // Do NOT abort here: even if no ack signal matched, Gemini may already be
        // generating with a DOM shape this check does not recognize. Continue into
        // the streaming loop, which has its own activity/content detection and timeout.
      }

      if (turnState.cancelled) return;

      // 5) Stream newly appended response container
      const startedAt = Date.now();
      let targetResp = null;
      let prevTargetResp = null;
      let lastText = '';
      let lastRawMd = '';
      let lastThought = '';
      let lastChangeAt = Date.now();
      let lastStage = 'sending';
      const toolHandoffGraceMs = payload.toolHandoffGraceMs !== undefined ? Number(payload.toolHandoffGraceMs) : 3500;
      const staticSpinnerGraceMs = payload.staticSpinnerGraceMs !== undefined ? Number(payload.staticSpinnerGraceMs) : 6000;
      const approvalNoticeMs = payload.approvalNoticeMs !== undefined ? Number(payload.approvalNoticeMs) : 2500;
      const fsmFactory = (root.GWB_TURN_FSM && typeof root.GWB_TURN_FSM.createTurnFSM === 'function')
        ? root.GWB_TURN_FSM.createTurnFSM
        : function (cfg) {
            let _seen = false, _wasBusy = false, _toolSeen = false, _hadApproval = false, _approvalAt = 0, _state = 'SUBMITTING';
            return {
              markActivity: function () { _seen = true; },
              markTerminal: function (s) { _state = s; },
              getState: function () { return _state; },
              step: function (sig) {
                const now = sig.now || Date.now();
                if (sig.stopVisible || sig.activeCardsCount > 0 || sig.spinning || sig.netActiveStreams > 0) _seen = true;
                if (sig.activeCardsCount > 0 || sig.toolExecSpinning || sig.toolCardCount > 0 || (sig.spinning && sig.hasToolCardInResp)) _toolSeen = true;
                let stage = '', stageDetail = '';
                if (sig.activeCardsCount > 0) {
                  _hadApproval = true;
                  if (!_approvalAt) _approvalAt = now;
                  if (now - _approvalAt >= cfg.approvalNoticeMs) {
                    _state = 'WAITING_APPROVAL'; stage = 'waiting_approval'; stageDetail = 'Gemini Web is waiting for tool confirmation in browser...';
                  } else {
                    _state = 'TOOL_EXEC'; stage = 'tool_call'; stageDetail = 'Gemini Web is invoking an MCP tool...';
                  }
                } else {
                  _approvalAt = 0;
                  if (sig.toolExecSpinning || (sig.spinning && sig.hasToolCardInResp)) {
                    _state = 'TOOL_EXEC'; stage = 'tool_call'; stageDetail = 'Gemini Web is invoking an MCP tool...';
                  } else if ((sig.stopVisible || sig.netActiveStreams > 0) && !sig.hasText) {
                    _state = 'THINKING'; stage = 'thinking';
                  } else if ((sig.stopVisible || sig.netActiveStreams > 0) && sig.hasText) {
                    _state = 'STREAMING'; stage = 'generating';
                  } else if (sig.hasResponseContent) {
                    _state = 'SETTLING';
                  }
                }
                const busy = !!(sig.stopVisible || sig.activeCardsCount > 0 || sig.toolExecSpinning || sig.netActiveStreams > 0);
                const resetIdle = _wasBusy && !busy;
                _wasBusy = busy;
                const effIdle = resetIdle ? 0 : sig.idleMs;
                const effSettle = (_hadApproval || _toolSeen) ? Math.max(cfg.settleMs, cfg.toolHandoffGraceMs) : cfg.settleMs;
                const nonToolBlocking = sig.spinning && !sig.toolExecSpinning && effIdle < Math.max(effSettle, cfg.staticSpinnerGraceMs);
                return {
                  state: _state, stage: stage, stageDetail: stageDetail, resetIdle: resetIdle, seenActivity: _seen,
                  canFinish: !sig.stopVisible && sig.netActiveStreams === 0 && sig.activeCardsCount === 0 && !sig.toolExecSpinning && !nonToolBlocking && (_seen || sig.elapsedMs > 4000) && sig.hasResponseContent && effIdle >= effSettle
                };
              }
            };
          };
      const turnFsm = fsmFactory({
        settleMs: settleMs,
        toolHandoffGraceMs: toolHandoffGraceMs,
        staticSpinnerGraceMs: staticSpinnerGraceMs,
        approvalNoticeMs: approvalNoticeMs
      });
      const seenToolCards = new WeakSet();
      const expandedThoughtBtns = new WeakSet();
      let toolCardCount = 0;

      const emitStage = function (stage, detail) {
        if (stage === lastStage && stage !== 'chip_fallback') return;
        lastStage = stage;
        sendBridgeEvent({ type: 'TURN_STAGE', turnId: turnId, stage: stage, detail: detail || '' });
      };

      await new Promise(function (resolve, reject) {
        let finished = false;
        let pollTimer = 0;
        let mutTimer = 0;
        let observer = null;

        function finish(err, finalText) {
          if (finished) return;
          finished = true;
          if (pollTimer) clearInterval(pollTimer);
          netState.onPayloadCallback = null;
          if (mutTimer) { clearTimeout(mutTimer); mutTimer = 0; }
          if (observer) observer.disconnect();
          if (err) reject(err);
          else resolve(finalText);
        }

        turnState.cleanup = function () {
          finish(new Error('Turn cancelled'));
        };

        if (turnState.cancelled) {
          finish(new Error('Turn cancelled'));
          return;
        }

        function checkProgress() {
          if (finished || turnState.cancelled) return;

          if (Date.now() - startedAt > timeoutMs) {
            finish(Object.assign(new Error('Turn timed out after ' + Math.round(timeoutMs / 1000) + 's'), { code: 'timeout' }));
            return;
          }

          // Locate newly appended response container (and re-bind if Angular/Task-mode replaced or detached it!)
          if (netState.streamFailed && netState.activeStreams === 0 && !finished) {
            finish(Object.assign(new Error('Generation stream failed'), { code: 'upstream_error' }));
            return;
          }

          const currentResps = getResponseContainers();
          function bindIfNewAnswer(candidate) {
            if (!candidate || candidate === lastBeforeResp) return false;
            const text = substantiveAnswerText(candidate);
            if (!text || text === beforeAnswerText || isPlaceholderAnswer(text)) return false;
            targetResp = candidate;
            turnFsm.markActivity();
            return true;
          }
          if (!targetResp || !targetResp.isConnected) {
            if (currentResps.length > beforeRespCount) {
              const newest = currentResps[currentResps.length - 1];
              if (!bindIfNewAnswer(newest) && newest && newest !== lastBeforeResp) {
                // Count increased but the markdown is not ready yet. Bind without calling the
                // previous answer "activity", so idle settle cannot finish on the old text.
                targetResp = newest;
              }
            } else if (currentResps.length) {
              bindIfNewAnswer(currentResps[currentResps.length - 1]);
            }
          } else if (currentResps.length > 0 && currentResps[currentResps.length - 1] !== targetResp) {
            bindIfNewAnswer(currentResps[currentResps.length - 1]);
          }

          // Count confirmation / tool cards observed during this turn
          const confCards = document.querySelectorAll('remy-confirmation-card-v2, tool-call-card');
          for (const c of confCards) {
            // Only count cards belonging to this turn. Historically visible cards
            // from earlier prompts must not extend the current settle window.
            if (!seenToolCards.has(c) && targetResp && targetResp.contains(c) && isVisible(c)) {
              seenToolCards.add(c);
              toolCardCount++;
            }
          }

          const stopVisible = isStopButtonVisible();
          const activeCards = getVisibleConfirmationCards(targetResp);
          const toolExecSpinning = hasActiveToolExecution(targetResp);
          const spinning = toolExecSpinning || hasActiveToolOrThinkingSpinner(targetResp);

          if (targetResp && targetResp !== prevTargetResp) {
            prevTargetResp = targetResp;
            lastChangeAt = Date.now();
          }

          const hasToolCardInResp = !!(targetResp && targetResp.querySelector(SEL.toolCards));
          if (netState.lastChunkAt > lastChangeAt) {
            lastChangeAt = netState.lastChunkAt;
          }
          const preStep = turnFsm.step({
            now: Date.now(),
            stopVisible: stopVisible,
            activeCardsCount: activeCards.length,
            toolExecSpinning: toolExecSpinning,
            spinning: spinning,
            hasToolCardInResp: hasToolCardInResp,
            toolCardCount: toolCardCount,
            netActiveStreams: netState.activeStreams,
            netStreamCleanEnd: !!(netState.streamEndedCleanly && netState.streamHasPayload && netState.activeStreams === 0),
            hasText: !!lastText,
            hasResponseContent: !!(lastText || (targetResp && targetResp.querySelector(SEL.responseMedia))),
            idleMs: Date.now() - lastChangeAt,
            elapsedMs: Date.now() - startedAt
          });
          if (preStep.stage) {
            emitStage(preStep.stage, preStep.stageDetail);
          }
          if (preStep.resetIdle) {
            lastChangeAt = Date.now();
          }

          // Check for error banners / context limits
          const pageErr = detectComposerOrPageError(targetResp);
          if (pageErr && !stopVisible && !activeCards.length) {
            finish(Object.assign(new Error(pageErr.error), { code: pageErr.code }));
            return;
          }

          // Auto-expand collapsed model-thoughts panel while thinking so live thoughts stream immediately
          if (targetResp && stopVisible) {
            autoExpandThoughtsIfCollapsed(targetResp, expandedThoughtBtns);
          }

          // Extract live thinking trace: prefer raw StreamGenerate network payload, fall back to DOM
          const netThoughtNow = (netState.streamHasPayload && netState.streamThought) ? netState.streamThought : '';
          if (netThoughtNow || targetResp) {
            const thought = netThoughtNow || (targetResp ? extractThinkingText(targetResp) : '');
            if (thought && thought !== lastThought) {
              let tDelta = '';
              if (thought.startsWith(lastThought)) {
                tDelta = thought.slice(lastThought.length);
              } else {
                let p = 0;
                const maxP = Math.min(lastThought.length, thought.length);
                while (p < maxP && lastThought.charCodeAt(p) === thought.charCodeAt(p)) p++;
                tDelta = thought.slice(p);
                if (lastThought && tDelta && !tDelta.startsWith('\n')) tDelta = '\n' + tDelta;
              }
              lastThought = thought;
              lastChangeAt = Date.now();
              if (tDelta) {
                sendBridgeEvent({
                  type: 'THOUGHT_DELTA',
                  turnId: turnId,
                  delta: tDelta,
                  fullThought: thought
                });
              }
            }
          }

          // Extract current Markdown: prefer raw StreamGenerate network stream on single-stream turns
          // (zero DOM scraping), falling back to DOM extraction on multi-stream Task turns or when
          // network payload is unavailable.
          const isMultiStreamTurn = netState.turnStreamCount > 1;
          const netMdNow = (!isMultiStreamTurn && netState.streamHasPayload && netState.streamText) ? netState.streamText : '';
          if (netMdNow || targetResp) {
            const usingNetStream = !!netMdNow;
            const rawMd = usingNetStream ? netMdNow : extractResponseMarkdown(targetResp);
            if (rawMd && rawMd !== lastRawMd) {
              lastRawMd = rawMd;
              lastChangeAt = Date.now();
            }
            let md = rawMd;
            if (!usingNetStream && stopVisible && md) {
              if (/\n```$/.test(md)) {
                md = md.slice(0, -4);
              } else if (/(?:^|\n)\|[^\n]*\|$/.test(md)) {
                const lines = md.split('\n');
                const lastLine = lines[lines.length - 1];
                if (/^\|(?:\s*:?-{2,}:?\s*\|)+$/.test(lastLine.trim())) {
                  lines.pop();
                  if (lines.length && /^\|[^\n]*\|$/.test(lines[lines.length - 1].trim())) {
                    lines.pop();
                  }
                } else {
                  lines.pop();
                }
                md = lines.join('\n').replace(/\n+$/, '');
              }
            }
            if (md && md !== lastText) {
              const delta = computeMarkdownDelta(lastText, md);
              lastText = md;
              lastChangeAt = Date.now();
              if (md) emitStage('generating');
              if (delta) {
                sendBridgeEvent({
                  type: 'STREAM_DELTA',
                  turnId: turnId,
                  delta: delta,
                  fullText: md
                });
              }
            }
          }

          // Check Turn-Done condition via explicit Turn FSM (network stream + DOM signals)
          const idleMs = Date.now() - lastChangeAt;
          const elapsed = Date.now() - startedAt;
          const mediaEl = targetResp && targetResp.querySelector(SEL.responseMedia);
          const mediaInToolCard = !!(mediaEl && mediaEl.closest && mediaEl.closest('tool-call-card, remy-confirmation-card-v2, remy-confirmation-card'));
          const hasResponseContent = !!(lastText && !isPlaceholderAnswer(lastText)) || !!(mediaEl && !mediaInToolCard);
          const doneStep = turnFsm.step({
            now: Date.now(),
            stopVisible: stopVisible,
            activeCardsCount: activeCards.length,
            toolExecSpinning: toolExecSpinning,
            spinning: spinning,
            hasToolCardInResp: hasToolCardInResp,
            toolCardCount: toolCardCount,
            netActiveStreams: netState.activeStreams,
            netStreamCleanEnd: !!(netState.streamEndedCleanly && netState.streamHasPayload && netState.activeStreams === 0),
            hasText: !!lastText,
            hasResponseContent: hasResponseContent,
            idleMs: idleMs,
            elapsedMs: elapsed
          });

          if (doneStep.canFinish) {
            turnFsm.markTerminal('COMPLETED');
            finish(null, lastText);
          } else if (
            !stopVisible &&
            netState.activeStreams === 0 &&
            !spinning &&
            activeCards.length === 0 &&
            doneStep.seenActivity &&
            !hasResponseContent &&
            elapsed > 45000 &&
            idleMs >= 15000
          ) {
            // Fallback: if Gemini finished without matching primary .markdown selector, grab innerText
            const fallbackTxt = targetResp ? normText(targetResp.innerText || '') : '';
            // The UI can render only the speaker label before the answer arrives.
            // Keep waiting instead of treating that placeholder as a completed response.
            if (fallbackTxt && !isPlaceholderAnswer(fallbackTxt) && !targetResp.querySelector('tool-call-card, remy-confirmation-card-v2')) {
              finish(null, fallbackTxt);
            }
          }
        }

        netState.onPayloadCallback = checkProgress;
        observer = new MutationObserver(function () {
          if (mutTimer) return;
          mutTimer = setTimeout(function () {
            mutTimer = 0;
            checkProgress();
          }, 40);
        });
        if (document.body) {
          observer.observe(document.body, {
            childList: true,
            subtree: true,
            characterData: true
          });
        }
        pollTimer = setInterval(checkProgress, 50);
        // Immediately consume any fast StreamGenerate payload that arrived during submit-ack.
        if (netState.streamHasPayload) {
          checkProgress();
        }
      });

      if (turnState.cancelled) return;

      // 6) Capture generated output images & files before TURN_DONE
      const outputImages = await captureResponseImages(targetResp, minCapturePx);
      if (!turnState.cancelled && outputImages.length) {
        sendBridgeEvent({
          type: 'OUTPUT_IMAGES',
          turnId: turnId,
          images: outputImages
        });
      }
      if (payload.autoDownloadFiles !== false && targetResp && !turnState.cancelled) {
        await captureResponseFiles(targetResp, turnId);
      }

      // 7) Emit TURN_DONE (always do one final DOM read in case trailing chars or reflow rendered right at settle)
      if ((targetResp || netState.streamText) && !turnState.cancelled) {
        const domFreshMd = targetResp ? extractResponseMarkdown(targetResp) : '';
        const preferNetFinal = (
          netState.turnStreamCount <= 1 &&
          netState.streamHasPayload &&
          netState.streamText &&
          netState.streamText.length >= domFreshMd.length
        );
        const freshMd = preferNetFinal
          ? netState.streamText
          : (domFreshMd || netState.streamText);
        if (freshMd && freshMd !== lastText) {
          const extraDelta = computeMarkdownDelta(lastText, freshMd);
          if (extraDelta) {
            sendBridgeEvent({
              type: 'STREAM_DELTA',
              turnId: turnId,
              delta: extraDelta,
              fullText: freshMd
            });
          }
          lastText = freshMd;
        } else if (!lastText && freshMd && !isPlaceholderAnswer(freshMd)) {
          lastText = freshMd;
        }
      }
      if (turnState.cancelled) return;
      turnState.terminalEmitted = true;
      const doneMeta = getActiveConversationMeta();
      sendBridgeEvent({
        type: 'TURN_DONE',
        turnId: turnId,
        finalText: lastText,
        toolCards: toolCardCount,
        activeModel: getActiveModelLabel(),
        url: location.href,
        conversationId: doneMeta.conversationId,
        conversationTitle: doneMeta.conversationTitle,
        isNewChat: doneMeta.isNewChat
      });
    } catch (err) {
      if (!turnState.cancelled) {
        turnState.emitError((err && err.code) || 'turn_error', String(err && err.message || err));
      }
    } finally {
      if (activeTurn === turnState) activeTurn = null;
    }
  }

  /* --------------------------------------------------- Message Listener */

  chrome.runtime.onMessage.addListener(function (msg, sender, sendResponse) {
    if (!msg || typeof msg !== 'object') return;

    if (msg.type === 'BRIDGE_DOM_STATUS') {
      const convMeta = getActiveConversationMeta();
      sendResponse({
        ok: true,
        url: location.href,
        editorReady: !!findEditor(),
        activeModel: getActiveModelLabel(),
        thinkingLevel: getActiveThinkingLevel(),
        chatMode: getActiveChatMode(),
        userTurns: countExistingUserTurns(),
        conversationId: convMeta.conversationId,
        conversationTitle: convMeta.conversationTitle,
        isNewChat: convMeta.isNewChat
      });
      return true;
    }

    if (msg.type === 'BRIDGE_SWITCH_THINKING') {
      switchThinkingLevel((msg.payload && msg.payload.target) || '')
        .then(function (r) { sendResponse(r); })
        .catch(function (e) { sendResponse({ ok: false, error: String(e && e.message || e) }); });
      return true;
    }

    if (msg.type === 'BRIDGE_SWITCH_CHAT_MODE') {
      switchChatMode('task')
        .then(function (r) { sendResponse(r); })
        .catch(function (e) { sendResponse({ ok: false, error: String(e && e.message || e) }); });
      return true;
    }

    if (msg.type === 'BRIDGE_INSPECT_DOM') {
      inspectDom((msg.payload && msg.payload.action) || 'summary')
        .then(function (r) { sendResponse(r); })
        .catch(function (e) { sendResponse({ ok: false, error: String(e && e.message || e) }); });
      return true;
    }

    if (msg.type === 'BRIDGE_STOP_TURN') {
      if (msg.turnId && activeTurn && msg.turnId !== activeTurn.turnId) {
        sendResponse({ ok: true, clickedStop: false, ignoredStaleTurn: true });
        return false;
      }
      let clicked = false;
      const candidates = document.querySelectorAll(
        'button[aria-label*="Stop" i], button[aria-label*="Cancel" i], button[aria-label*="停止"], button[aria-label*="取消"], button.stop, button.send-button'
      );
      for (const el of candidates) {
        if (isStopButtonElement(el)) {
          dispatchRealClick(el);
          clicked = true;
          break;
        }
      }
      if (activeTurn) {
        activeTurn.cancel('Interrupted by user');
      }
      sendResponse({ ok: true, clickedStop: clicked });
      return false;
    }

    if (msg.type === 'BRIDGE_SEND_PROMPT') {
      sendResponse({ ok: true, accepted: true });
      runTurn(msg.payload || {});
      return true;
    }

    if (msg.type === 'BRIDGE_UPLOAD_ONLY') {
      (async function () {
        try {
          const editor = findEditor();
          if (!editor) {
            sendResponse({ ok: false, error: 'Gemini composer editor not found.' });
            return;
          }
          const imgs = (msg.payload && msg.payload.images) || [];
          await attachImages(editor, imgs, 'upload_' + Date.now());
          sendResponse({ ok: true });
        } catch (e) {
          sendResponse({ ok: false, error: String(e && e.message || e) });
        }
      })();
      return true;
    }

    if (msg.type === 'BRIDGE_LIST_CONVERSATIONS') {
      listConversations()
        .then(function (r) { sendResponse(r); })
        .catch(function (e) { sendResponse({ ok: false, items: [], error: String(e && e.message || e) }); });
      return true;
    }

    if (msg.type === 'BRIDGE_OPEN_CONVERSATION_CLICK') {
      openConversationByClick((msg.payload && msg.payload.title) || '')
        .then(function (r) { sendResponse(r); })
        .catch(function (e) { sendResponse({ ok: false, error: String(e && e.message || e) }); });
      return true;
    }

    if (msg.type === 'BRIDGE_NEW_CHAT') {
      openNewChat()
        .then(function (r) { sendResponse(r); })
        .catch(function (e) { sendResponse({ ok: false, error: String(e && e.message || e) }); });
      return true;
    }

    if (msg.type === 'BRIDGE_LIST_MODELS') {
      listModels()
        .then(function (r) { sendResponse(r); })
        .catch(function (e) { sendResponse({ ok: false, error: String(e && e.message || e) }); });
      return true;
    }

    if (msg.type === 'BRIDGE_SWITCH_MODEL') {
      switchModel((msg.payload && msg.payload.target) || '')
        .then(function (r) { sendResponse(r); })
        .catch(function (e) { sendResponse({ ok: false, error: String(e && e.message || e) }); });
      return true;
    }

    if (msg.type === 'BRIDGE_LIST_GENERATED_FILES') {
      try {
        sendResponse({
          ok: true,
          files: collectGeneratedFilesInRoot(document, {
            includeCollapsed: !!(msg.payload && msg.payload.includeCollapsed)
          })
        });
      } catch (e) {
        sendResponse({ ok: false, files: [], error: String(e && e.message || e) });
      }
      return true;
    }

    if (msg.type === 'BRIDGE_RESOLVE_GENERATED_FILES') {
      try {
        const files = resolveGeneratedFilesForSelector(
          msg.payload && msg.payload.selector,
          { includeCollapsed: !!(msg.payload && msg.payload.includeCollapsed) }
        );
        sendResponse({ ok: true, files: files });
      } catch (e) {
        sendResponse({ ok: false, files: [], error: String(e && e.message || e) });
      }
      return true;
    }

    if (msg.type === 'BRIDGE_GET_RPC_META') {
      (async function () {
        if (
          !netState.sessionMeta.at &&
          typeof window !== 'undefined' &&
          typeof window.postMessage === 'function' &&
          typeof location !== 'undefined' &&
          location.origin &&
          location.origin !== 'null'
        ) {
          try {
            window.postMessage({ source: 'gwb-bridge-dom', type: 'gwb-net-rpc-meta-req', requestId: String(Date.now()) }, location.origin);
          } catch (e) { /* ignore */ }
          await sleep(120);
        }
        sendResponse({ ok: !!netState.sessionMeta.at, meta: Object.assign({}, netState.sessionMeta) });
      })();
      return true;
    }

    if (msg.type === 'BRIDGE_CONVERSATION_PROGRESS') {
      try {
        sendResponse(collectConversationProgress(msg.payload || {}));
      } catch (e) {
        sendResponse({ ok: false, error: String(e && e.message || e) });
      }
      return true;
    }

    if (msg.type === 'BRIDGE_SCRAPE_USAGE_INLINE') {
      const txt = document.body ? normText(document.body.innerText) : '';
      const curM = txt.match(/(?:Current\s+usage|当前用量|当前使用量|本周期用量|当前额度)[^0-9%]{0,40}(\d{1,3})\s*%/i);
      const wkM = txt.match(/(?:Weekly\s+limit|每周限额|每周用量|每周额度)[^0-9%]{0,40}(\d{1,3})\s*%/i);
      if (curM || wkM) {
        sendResponse({
          ok: true,
          found: true,
          usage: {
            currentPct: curM ? Number(curM[1]) : null,
            currentReset: '',
            weeklyPct: wkM ? Number(wkM[1]) : null,
            weeklyReset: '',
            fetchedAt: new Date().toISOString()
          }
        });
      } else {
        sendResponse({ ok: true, found: false });
      }
      return true;
    }
  });

  // Notify Service Worker once page DOM is ready
  setTimeout(function () {
    const readyMeta = getActiveConversationMeta();
    sendBridgeEvent({
      type: 'TAB_READY',
      url: location.href,
      activeModel: getActiveModelLabel(),
      editorReady: !!findEditor(),
      conversationId: readyMeta.conversationId,
      conversationTitle: readyMeta.conversationTitle,
      isNewChat: readyMeta.isNewChat
    });
  }, 1500);

  root.GeminiBridgeDOM = {
    findEditor: findEditor,
    getActiveModelLabel: getActiveModelLabel,
    getActiveConversationMeta: getActiveConversationMeta,
    listModels: listModels,
    switchModel: switchModel,
    extractResponseMarkdown: extractResponseMarkdown,
    collectConversationProgress: collectConversationProgress
  };
})(typeof globalThis !== 'undefined' ? globalThis : window);

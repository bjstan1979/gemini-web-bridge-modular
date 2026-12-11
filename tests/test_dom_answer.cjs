// Exercise the actual extension DOM engine:
//   1. Zero-size occluded & CSS-hidden answer extraction
//   2. Early BRIDGE_STOP_TURN cancellation before Send / stream cleanup (Issue #6)
//   3. Late non-prefix Markdown reflow before TURN_DONE (Issue #6)
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '..', 'extension', 'src', 'content', 'bridge-dom.js'), 'utf8');

function makeElement(tag) {
  const el = {
    nodeType: 1,
    tagName: tag.toUpperCase(),
    isConnected: true,
    hidden: false,
    disabled: false,
    className: '',
    innerText: '',
    textContent: '',
    parentElement: null,
    childNodes: [],
    style: { display: 'block', visibility: 'visible', opacity: '1' },
    attrs: {},
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getBoundingClientRect() { return { left: 0, top: 0, width: 100, height: 30 }; },
    closest() { return null; },
    contains(other) { return other === this; },
    querySelectorAll() { return []; },
    querySelector() { return null; },
    focus() {},
    click() {},
    dispatchEvent() { return true; },
  };
  return el;
}

// 1) Zero-size answer & hidden/thought filtering
(function testZeroSizeAnswer() {
  const context = {
    chrome: { runtime: { onMessage: { addListener() {} } } },
    window: { getComputedStyle: (el) => el.style },
    document: {},
    Node: { ELEMENT_NODE: 1, TEXT_NODE: 3 },
    setTimeout() {},
  };
  vm.runInNewContext(source, context);

  const answer = 'Hello from an occluded Chromium window.';
  const container = makeElement('model-response');
  const root = makeElement('message-content');
  root.getBoundingClientRect = () => ({ width: 0, height: 0 });
  root.parentElement = container;
  root.childNodes = [{ nodeType: 3, nodeValue: answer }];
  container.querySelectorAll = (sel) => (sel === 'message-content, .model-response-text' ? [root] : []);
  const extract = context.GeminiBridgeDOM.extractResponseMarkdown;

  assert.equal(extract(container), answer, 'zero geometry must not hide a CSS-visible answer');
  root.style.display = 'none';
  assert.equal(extract(container), '', 'CSS-hidden answer must be ignored');
  root.style.display = 'block';
  container.style.visibility = 'hidden';
  assert.equal(extract(container), '', 'answer hidden by an ancestor must be ignored');
  container.style.visibility = 'visible';
  root.closest = () => ({ tagName: 'MODEL-THOUGHTS' });
  assert.equal(extract(container), '', 'thinking content must be ignored');
})();

// 2) Early BRIDGE_STOP_TURN before Send click / Promise cleanup (Issue #6)
async function testEarlyCancelBeforeSend() {
  const events = [];
  let listener = null;
  let sendClicked = false;
  let observerStarted = false;
  let observerDisconnected = false;

  const editor = makeElement('div');
  editor.className = 'ql-editor';
  editor.attrs['contenteditable'] = 'true';
  editor.innerText = '';
  editor.textContent = '';

  const sendBtn = makeElement('button');
  sendBtn.attrs['aria-label'] = 'Send message';
  sendBtn.click = () => { sendClicked = true; };

  const context = {
    chrome: {
      runtime: {
        onMessage: { addListener(fn) { listener = fn; } },
        sendMessage(msg) {
          if (msg && msg.type === 'BRIDGE_EVENT') events.push(msg.event);
          return Promise.resolve();
        },
      },
    },
    window: {
      getComputedStyle: (el) => el.style,
      getSelection: () => ({ removeAllRanges() {}, addRange() {} }),
    },
    document: {
      body: makeElement('body'),
      createRange: () => ({ selectNodeContents() {}, collapse() {} }),
      execCommand(cmd, _ui, val) {
        if (cmd === 'delete') { editor.innerText = ''; editor.textContent = ''; return true; }
        if (cmd === 'insertText') { editor.innerText += val; editor.textContent += val; return true; }
        return false;
      },
      querySelectorAll(sel) {
        if (sel.includes('ql-editor')) return [editor];
        if (sel.includes('Send')) return [sendBtn];
        return [];
      },
      querySelector() { return null; },
    },
    location: { href: 'https://gemini.google.com/app', pathname: '/app' },
    Node: { ELEMENT_NODE: 1, TEXT_NODE: 3 },
    PointerEvent: function PointerEvent(t) { this.type = t; },
    MouseEvent: function MouseEvent(t) { this.type = t; },
    KeyboardEvent: function KeyboardEvent(t) { this.type = t; },
    InputEvent: function InputEvent(t) { this.type = t; },
    Event: function Event(t) { this.type = t; },
    MutationObserver: function MutationObserver() {
      this.observe = () => { observerStarted = true; };
      this.disconnect = () => { observerDisconnected = true; };
    },
    setTimeout,
    clearTimeout,
    setInterval,
    clearInterval,
    Date,
    Promise,
  };
  vm.runInNewContext(source, context);
  assert.ok(listener, 'onMessage listener should be registered');

  listener({ type: 'BRIDGE_SEND_PROMPT', payload: { turnId: 'turn_cancel_1', text: 'PROMPT_A' } }, {}, () => {});
  await new Promise((r) => setTimeout(r, 15));
  listener({ type: 'BRIDGE_STOP_TURN' }, {}, () => {});
  await new Promise((r) => setTimeout(r, 150));

  assert.equal(sendClicked, false, 'cancelled turn must NEVER click Send');
  assert.equal(editor.innerText, '', 'cancelled prompt must be cleared from composer');
  assert.equal(observerStarted, false, 'cancelled turn must not leak a MutationObserver');
  assert.equal(observerDisconnected, false);
  const termEvents = events.filter((e) => e.type === 'TURN_ERROR' || e.type === 'TURN_DONE');
  assert.equal(termEvents.length, 1, 'exactly one terminal event must be emitted');
  assert.equal(termEvents[0].type, 'TURN_ERROR');
  assert.equal(termEvents[0].code, 'interrupted');
}

// 3) Late non-prefix reflow between finish() and TURN_DONE (Issue #6)
async function testLateReflowBeforeTurnDone() {
  const events = [];
  let listener = null;
  let stage = 'initial';

  const editor = makeElement('div');
  editor.className = 'ql-editor';
  editor.attrs['contenteditable'] = 'true';

  const sendBtn = makeElement('button');
  sendBtn.attrs['aria-label'] = 'Send message';

  const respContainer = makeElement('model-response');
  const msgContent = makeElement('message-content');
  msgContent.parentElement = respContainer;
  msgContent.childNodes = [{ nodeType: 3, nodeValue: 'abc' }];
  respContainer.querySelectorAll = (sel) => {
    if (sel === 'message-content, .model-response-text') return [msgContent];
    if (sel === 'img') {
      // Simulate DOM reflow occurring during captureResponseImages()
      if (stage === 'sent') {
        stage = 'reflowed';
        const strong = makeElement('strong');
        strong.childNodes = [{ nodeType: 3, nodeValue: 'e' }];
        msgContent.childNodes = [{ nodeType: 3, nodeValue: 'abd' }, strong];
      }
      return [];
    }
    return [];
  };

  let responses = [];
  sendBtn.click = () => {
    stage = 'sent';
    responses = [respContainer];
  };

  const context = {
    chrome: {
      runtime: {
        onMessage: { addListener(fn) { listener = fn; } },
        sendMessage(msg) {
          if (msg && msg.type === 'BRIDGE_EVENT') events.push(msg.event);
          return Promise.resolve();
        },
      },
    },
    window: {
      getComputedStyle: (el) => el.style,
      getSelection: () => ({ removeAllRanges() {}, addRange() {} }),
    },
    document: {
      body: makeElement('body'),
      createRange: () => ({ selectNodeContents() {}, collapse() {} }),
      execCommand(cmd, _ui, val) {
        if (cmd === 'delete') { editor.innerText = ''; editor.textContent = ''; return true; }
        if (cmd === 'insertText') { editor.innerText += val; editor.textContent += val; return true; }
        return false;
      },
      querySelectorAll(sel) {
        if (sel.includes('ql-editor')) return [editor];
        if (sel.includes('Send')) return [sendBtn];
        if (sel === 'model-response') return responses;
        return [];
      },
      querySelector() { return null; },
    },
    location: { href: 'https://gemini.google.com/app', pathname: '/app' },
    Node: { ELEMENT_NODE: 1, TEXT_NODE: 3 },
    PointerEvent: function PointerEvent(t) { this.type = t; },
    MouseEvent: function MouseEvent(t) { this.type = t; },
    KeyboardEvent: function KeyboardEvent(t) { this.type = t; },
    InputEvent: function InputEvent(t) { this.type = t; },
    Event: function Event(t) { this.type = t; },
    MutationObserver: function MutationObserver() {
      this.observe = () => {};
      this.disconnect = () => {};
    },
    setTimeout,
    clearTimeout,
    setInterval,
    clearInterval,
    Date,
    Promise,
  };
  vm.runInNewContext(source, context);

  listener({ type: 'BRIDGE_SEND_PROMPT', payload: { turnId: 'turn_reflow_1', text: 'hi', settleMs: 60 } }, {}, () => {});
  const deadline = Date.now() + 4000;
  while (Date.now() < deadline && !events.some((e) => e.type === 'TURN_DONE')) {
    await new Promise((r) => setTimeout(r, 30));
  }

  const deltas = events.filter((e) => e.type === 'STREAM_DELTA').map((e) => e.delta);
  const done = events.find((e) => e.type === 'TURN_DONE');
  assert.ok(done, 'TURN_DONE must be emitted');
  assert.equal(done.finalText, 'abd**e**');
  assert.ok(deltas.length >= 2, 'late non-prefix reflow must emit an extra STREAM_DELTA');
  assert.ok(deltas.join('').includes('d**e**'), 'reflow tail must be streamed: ' + JSON.stringify(deltas));
}

// 4) Generated-file discovery & selector resolution
async function testGeneratedFileDiscovery() {
  let listener = null;

  const resp1 = makeElement('model-response');
  const resp2 = makeElement('model-response');
  const gf1 = makeElement('generated-file');
  const gf2 = makeElement('generated-file');
  const gfThought = makeElement('generated-file');

  function makeNameEl(title) {
    const el = makeElement('div');
    el.className = 'file-name-lr';
    el.attrs.title = title;
    el.textContent = title.replace(/\.[^.]+$/, '');
    return el;
  }
  function makeTypeEl(t) {
    const el = makeElement('div');
    el.className = 'file-type-lr';
    el.textContent = t;
    return el;
  }

  gf1.querySelector = (sel) => (sel === '.file-name-lr' ? makeNameEl('first.zip') : (sel === '.file-type-lr' ? makeTypeEl('ZIP') : null));
  gf1.closest = (sel) => (sel === 'model-response' ? resp1 : null);

  gf2.querySelector = (sel) => (sel === '.file-name-lr' ? makeNameEl('latest.csv') : (sel === '.file-type-lr' ? makeTypeEl('CSV') : null));
  gf2.closest = (sel) => (sel === 'model-response' ? resp2 : null);

  gfThought.querySelector = (sel) => (sel === '.file-name-lr' ? makeNameEl('hidden.txt') : null);
  gfThought.closest = (sel) => (sel.includes('model-thoughts') ? makeElement('model-thoughts') : resp2);

  const context = {
    chrome: {
      runtime: {
        onMessage: { addListener(fn) { listener = fn; } },
        sendMessage() { return Promise.resolve(); },
      },
    },
    window: { getComputedStyle: (el) => el.style },
    document: {
      body: makeElement('body'),
      querySelectorAll(sel) {
        if (sel === 'model-response') return [resp1, resp2];
        if (sel === 'generated-file') return [gf1, gf2, gfThought];
        return [];
      },
      querySelector() { return null; },
    },
    location: { href: 'https://gemini.google.com/app', pathname: '/app' },
    Node: { ELEMENT_NODE: 1, TEXT_NODE: 3 },
    setTimeout,
  };
  vm.runInNewContext(source, context);

  const listResp = await new Promise((resolve) => listener({ type: 'BRIDGE_LIST_GENERATED_FILES' }, {}, resolve));
  assert.equal(listResp.ok, true);
  assert.equal(listResp.files.length, 2, 'thought-scoped generated-file must be ignored');
  assert.equal(listResp.files[0].filename, 'first.zip');
  assert.equal(listResp.files[1].filename, 'latest.csv');

  const latestResp = await new Promise((resolve) => listener({ type: 'BRIDGE_RESOLVE_GENERATED_FILES', payload: { selector: { mode: 'latest' } } }, {}, resolve));
  assert.deepEqual(Array.from(latestResp.files.map((f) => f.filename)), ['latest.csv']);

  const idxResp = await new Promise((resolve) => listener({ type: 'BRIDGE_RESOLVE_GENERATED_FILES', payload: { selector: { mode: 'index', index: 1 } } }, {}, resolve));
  assert.deepEqual(Array.from(idxResp.files.map((f) => f.filename)), ['first.zip']);

  const nameResp = await new Promise((resolve) => listener({ type: 'BRIDGE_RESOLVE_GENERATED_FILES', payload: { selector: { mode: 'name', query: 'first' } } }, {}, resolve));
  assert.deepEqual(Array.from(nameResp.files.map((f) => f.filename)), ['first.zip']);

  const allResp = await new Promise((resolve) => listener({ type: 'BRIDGE_RESOLVE_GENERATED_FILES', payload: { selector: { mode: 'all' } } }, {}, resolve));
  assert.deepEqual(Array.from(allResp.files.map((f) => f.filename)), ['first.zip', 'latest.csv']);
}

// 5) Real-time conversation progress snapshot (BRIDGE_CONVERSATION_PROGRESS)
async function testConversationProgressInspection() {
  let listener = null;
  let stopVisible = true;
  let answerStr = '';
  let thoughtStr = 'Checking repo files...';
  let confirmBtns = [];

  const userEl = makeElement('user-query');
  userEl.innerText = 'You said\nPlease review the project';
  const respEl = makeElement('model-response');
  const msgEl = makeElement('message-content');
  msgEl.parentElement = respEl;
  msgEl.childNodes = [{ nodeType: 3, nodeValue: '' }];
  const thoughtBody = makeElement('p');
  thoughtBody.textContent = thoughtStr;

  const stopBtn = makeElement('button');
  stopBtn.attrs['aria-label'] = 'Stop generating';

  const confCard = makeElement('remy-confirmation-card-v2');
  confCard.textContent = 'Allow tool read_file? Allow Cancel';
  confCard.querySelectorAll = () => confirmBtns;

  const gf = makeElement('generated-file');
  const gfName = makeElement('div');
  gfName.className = 'file-name-lr';
  gfName.attrs.title = 'review.zip';
  gf.querySelector = (sel) => (sel === '.file-name-lr' ? gfName : null);
  gf.closest = (sel) => (sel === 'model-response' ? respEl : null);

  respEl.querySelectorAll = (sel) => {
    if (sel.includes('message-content')) {
      msgEl.childNodes = answerStr ? [{ nodeType: 3, nodeValue: answerStr }] : [];
      return answerStr ? [msgEl] : [];
    }
    if (sel.includes('thoughts-content')) return [thoughtBody];
    return [];
  };

  const context = {
    chrome: {
      runtime: {
        onMessage: { addListener(fn) { listener = fn; } },
        sendMessage() { return Promise.resolve(); },
      },
    },
    window: { getComputedStyle: (el) => el.style },
    document: {
      title: 'Gemini - Repo Review Task',
      body: makeElement('body'),
      querySelectorAll(sel) {
        if (sel.includes('user-query')) return [userEl];
        if (sel === 'model-response') return [respEl];
        if (sel.includes('button[aria-label*="Stop"')) return stopVisible ? [stopBtn] : [];
        if (sel.includes('remy-confirmation-card-v2')) return confirmBtns.length ? [confCard] : [];
        if (sel === 'generated-file') return [gf];
        return [];
      },
      querySelector() { return null; },
    },
    location: { href: 'https://gemini.google.com/app/abc123def456', pathname: '/app/abc123def456' },
    Node: { ELEMENT_NODE: 1, TEXT_NODE: 3, DOCUMENT_POSITION_FOLLOWING: 4 },
    setTimeout,
  };
  vm.runInNewContext(source, context);

  // Thinking phase (stop visible, no answer yet)
  let res = await new Promise((resolve) => listener({ type: 'BRIDGE_CONVERSATION_PROGRESS', payload: {} }, {}, resolve));
  assert.equal(res.ok, true);
  assert.equal(res.conversationId, 'abc123def456');
  assert.equal(res.title, 'Repo Review Task');
  assert.equal(res.phase, 'thinking');
  assert.equal(res.isGenerating, true);
  assert.equal(res.thoughtPreview, thoughtStr);

  // Waiting for tool approval phase
  confirmBtns = [makeElement('button'), makeElement('button')];
  res = await new Promise((resolve) => listener({ type: 'BRIDGE_CONVERSATION_PROGRESS', payload: {} }, {}, resolve));
  assert.equal(res.phase, 'waiting_approval');
  assert.equal(res.activeConfirmationCards, 1);

  // Generating phase (answer streaming)
  confirmBtns = [];
  answerStr = 'Step 1 complete, packaging archive now...';
  res = await new Promise((resolve) => listener({ type: 'BRIDGE_CONVERSATION_PROGRESS', payload: {} }, {}, resolve));
  assert.equal(res.phase, 'generating');
  assert.equal(res.answerPreview, answerStr);

  // Completed phase (stop gone, generated file present)
  stopVisible = false;
  res = await new Promise((resolve) => listener({ type: 'BRIDGE_CONVERSATION_PROGRESS', payload: {} }, {}, resolve));
  assert.equal(res.phase, 'completed');
  assert.equal(res.isGenerating, false);
  assert.equal(res.generatedFiles.length, 1);
  assert.equal(res.generatedFiles[0].filename, 'review.zip');

  // BRIDGE_DOM_STATUS also reports active conversation id & title
  const domStat = await new Promise((resolve) => listener({ type: 'BRIDGE_DOM_STATUS' }, {}, resolve));
  assert.equal(domStat.ok, true);
  assert.equal(domStat.conversationId, 'abc123def456');
  assert.equal(domStat.conversationTitle, 'Repo Review Task');
  assert.equal(domStat.isNewChat, false);
}

// 6) Wait for approval cards, tool spinners, and post-approval handoff without cutting off early
async function testConfirmationAndToolHandoffWaitsForCompletion() {
  const events = [];
  let listener = null;
  let stopVisible = true;
  let cardVisible = false;
  let cardBtnDisabled = false;
  let toolSpinnerVisible = false;
  let determinateBarVisible = false;

  const editor = makeElement('div');
  editor.className = 'ql-editor';
  editor.attrs['contenteditable'] = 'true';

  const sendBtn = makeElement('button');
  sendBtn.attrs['aria-label'] = 'Send message';

  const respContainer = makeElement('model-response');
  const msgContent = makeElement('message-content');
  msgContent.parentElement = respContainer;
  msgContent.childNodes = [{ nodeType: 3, nodeValue: '您确定要继续执行此操作吗？' }];

  const confCard = makeElement('remy-confirmation-card-v2');
  const allowBtn = makeElement('button');
  allowBtn.textContent = '允许';
  const cardSpinner = makeElement('mat-progress-spinner');
  confCard.querySelectorAll = (sel) => (sel.includes('button') ? [allowBtn] : []);

  const toolCard = makeElement('tool-call-card');
  toolCard.textContent = 'Running local command...';
  const determinateBar = makeElement('mat-progress-bar');
  determinateBar.attrs.mode = 'determinate';
  determinateBar.attrs['aria-valuenow'] = '100';
  toolCard.querySelectorAll = () => [];
  toolCard.querySelector = () => null;

  respContainer.querySelectorAll = (sel) => {
    if (sel === 'message-content, .model-response-text') return [msgContent];
    if (sel.includes('.tool-loading') || sel.includes('tool-call-card mat-progress-spinner')) {
      return toolSpinnerVisible ? [cardSpinner] : [];
    }
    if (sel.includes('mat-progress-bar') && sel.includes('.loading-indicator')) {
      return determinateBarVisible ? [determinateBar] : (toolSpinnerVisible ? [cardSpinner] : []);
    }
    if (sel.includes('tool-call-card')) return toolSpinnerVisible ? [toolCard] : [];
    return [];
  };
  respContainer.querySelector = (sel) => {
    if (sel.includes('tool-call-card')) return (toolSpinnerVisible || cardVisible) ? toolCard : null;
    return null;
  };
  respContainer.contains = (node) => node === cardSpinner || node === determinateBar || node === msgContent || node === toolCard;

  let responses = [];
  sendBtn.click = () => {
    responses = [respContainer];
  };

  const context = {
    chrome: {
      runtime: {
        onMessage: { addListener(fn) { listener = fn; } },
        sendMessage(msg) {
          if (msg && msg.type === 'BRIDGE_EVENT') events.push(msg.event);
          return Promise.resolve();
        },
      },
    },
    window: {
      getComputedStyle: (el) => el.style,
      getSelection: () => ({ removeAllRanges() {}, addRange() {} }),
    },
    document: {
      body: makeElement('body'),
      createRange: () => ({ selectNodeContents() {}, collapse() {} }),
      execCommand(cmd, _ui, val) {
        if (cmd === 'delete') { editor.innerText = ''; editor.textContent = ''; return true; }
        if (cmd === 'insertText') { editor.innerText += val; editor.textContent += val; return true; }
        return false;
      },
      querySelectorAll(sel) {
        if (sel.includes('ql-editor')) return [editor];
        if (sel.includes('Send')) return [sendBtn];
        if (sel === 'model-response') return responses;
        if (sel.includes('button[aria-label*="Stop"')) return stopVisible ? [Object.assign(makeElement('button'), { attrs: { 'aria-label': 'Stop' } })] : [];
        if (sel.includes('remy-confirmation-card-v2')) {
          allowBtn.disabled = cardBtnDisabled;
          return cardVisible ? [confCard] : [];
        }
        return [];
      },
      querySelector() { return null; },
    },
    location: { href: 'https://gemini.google.com/app', pathname: '/app' },
    Node: { ELEMENT_NODE: 1, TEXT_NODE: 3 },
    PointerEvent: function PointerEvent(t) { this.type = t; },
    MouseEvent: function MouseEvent(t) { this.type = t; },
    KeyboardEvent: function KeyboardEvent(t) { this.type = t; },
    InputEvent: function InputEvent(t) { this.type = t; },
    Event: function Event(t) { this.type = t; },
    MutationObserver: function MutationObserver() {
      this.observe = () => {};
      this.disconnect = () => {};
    },
    setTimeout,
    clearTimeout,
    setInterval,
    clearInterval,
    Date,
    Promise,
  };
  vm.runInNewContext(source, context);

  listener({
    type: 'BRIDGE_SEND_PROMPT',
    payload: {
      turnId: 'turn_approval_wait',
      text: 'run tool',
      settleMs: 50,
      approvalNoticeMs: 80,
      toolHandoffGraceMs: 260,
      staticSpinnerGraceMs: 120,
    },
  }, {}, () => {});

  // 1) Gemini emits confirmation text and opens a single-button approval card, Stop disappears
  await new Promise((r) => setTimeout(r, 90));
  cardVisible = true;
  stopVisible = false;
  // Poll for the stage instead of sleeping a fixed 150ms: prompt insertion is now chunked with
  // randomised pauses (human-paced typing), so the stage transition no longer lands at a fixed
  // wall-clock offset. Asserting the *condition* keeps this test about the FSM, not the typing speed.
  const approvalDeadline = Date.now() + 3000;
  while (
    Date.now() < approvalDeadline &&
    !events.some((e) => e.type === 'TURN_STAGE' && e.stage === 'waiting_approval')
  ) {
    await new Promise((r) => setTimeout(r, 10));
  }
  assert.equal(events.some((e) => e.type === 'TURN_DONE'), false, 'must NOT finish while confirmation card is active');
  const stagesBeforeClick = events.filter((e) => e.type === 'TURN_STAGE').map((e) => e.stage);
  assert.ok(stagesBeforeClick.includes('tool_call'), 'must report tool_call stage initially');
  assert.ok(stagesBeforeClick.includes('waiting_approval'), 'must escalate to waiting_approval while confirmation persists');

  // 2) User clicks Allow -> card buttons disable and spinner runs while Stop is still hidden
  cardBtnDisabled = true;
  cardVisible = false;
  toolSpinnerVisible = true;
  await new Promise((r) => setTimeout(r, 140));
  assert.equal(events.some((e) => e.type === 'TURN_DONE'), false, 'must NOT finish while tool spinner is running');

  // 3) Tool spinner clears and enters a brief 140ms post-tool gap before final text arrives
  toolSpinnerVisible = false;
  await new Promise((r) => setTimeout(r, 140));
  assert.equal(events.some((e) => e.type === 'TURN_DONE'), false, 'must honor handoff grace window right after approval/tool finishes');

  // 4) Final answer renders with a completed determinate progressbar (100%) still in DOM
  determinateBarVisible = true;
  msgContent.childNodes = [{ nodeType: 3, nodeValue: 'Final verified result.' }];
  const deadline = Date.now() + 2000;
  while (Date.now() < deadline && !events.some((e) => e.type === 'TURN_DONE')) {
    await new Promise((r) => setTimeout(r, 30));
  }

  const done = events.find((e) => e.type === 'TURN_DONE');
  assert.ok(done, 'TURN_DONE must be emitted once final result arrives and determinate bar is ignored');
  assert.equal(done.finalText, 'Final verified result.');
}

// 7) Verify bridge-ws.js OPEN_CONVERSATION waits for target answer hydration without ReferenceError
async function testOpenConversationHydratesLastReply() {
  const wsSource = fs.readFileSync(path.join(__dirname, '..', 'extension', 'src', 'background', 'bridge-ws.js'), 'utf8');
  const sentMsgs = [];
  let wsInstance = null;
  let tabListeners = [];
  let progressCalls = 0;

  const activeIntervals = new Set();
  const activeTimeouts = new Set();
  const ctxSetTimeout = (fn, ms, ...args) => {
    const id = setTimeout(() => {
      activeTimeouts.delete(id);
      fn(...args);
    }, ms);
    if (id && typeof id.unref === 'function') id.unref();
    activeTimeouts.add(id);
    return id;
  };
  const ctxClearTimeout = (id) => {
    activeTimeouts.delete(id);
    return clearTimeout(id);
  };
  const ctxSetInterval = (fn, ms, ...args) => {
    const id = setInterval(fn, ms, ...args);
    if (id && typeof id.unref === 'function') id.unref();
    activeIntervals.add(id);
    return id;
  };
  const ctxClearInterval = (id) => {
    activeIntervals.delete(id);
    return clearInterval(id);
  };

  const ctx = {
    console: { log() {}, warn() {} },
    setTimeout: ctxSetTimeout,
    clearTimeout: ctxClearTimeout,
    setInterval: ctxSetInterval,
    clearInterval: ctxClearInterval,
    Date,
    Promise,
    URL,
    Set,
    Map,
    Array,
    Object,
    String,
    Number,
    Boolean,
    RegExp,
    Math,
    Error,
    JSON,
    chrome: {
      runtime: {
        getManifest: () => ({ version: '1.3.19' }),
        onMessage: { addListener() {} },
        sendMessage() {},
        onStartup: { addListener() {} },
        onInstalled: { addListener() {} },
      },
      storage: { local: { get: async () => ({ gemini_bridge_settings: { token: 'tok' } }) }, onChanged: { addListener() {} } },
      alarms: { create() {}, onAlarm: { addListener() {} } },
      tabs: {
        onUpdated: {
          addListener(fn) { tabListeners.push(fn); },
          removeListener(fn) { tabListeners = tabListeners.filter((f) => f !== fn); },
        },
        query: async () => [{ id: 1, url: 'https://gemini.google.com/app', active: true }],
        get: async () => ({ id: 1, status: 'complete', url: 'https://gemini.google.com/app/conv_hist_1' }),
        update: async (id) => {
          setTimeout(() => {
            tabListeners.slice().forEach((fn) => fn(id, { status: 'complete' }, { id, url: 'https://gemini.google.com/app/conv_hist_1', status: 'complete' }));
          }, 15);
          return { id };
        },
        sendMessage: (_id, msg, cb) => {
          if (msg.type === 'BRIDGE_LIST_CONVERSATIONS') {
            return cb({ ok: true, items: [{ id: 'conv_hist_1', title: 'History Chat 1', url: 'https://gemini.google.com/app/conv_hist_1' }] });
          }
          if (msg.type === 'BRIDGE_DOM_STATUS') {
            return cb({ ok: true, url: 'https://gemini.google.com/app/conv_hist_1', editorReady: true, activeModel: 'Neon', chatMode: 'Task', userTurns: 2, conversationId: 'conv_hist_1', conversationTitle: 'History Chat 1', isNewChat: false });
          }
          if (msg.type === 'BRIDGE_CONVERSATION_PROGRESS') {
            progressCalls++;
            if (progressCalls === 1) {
              // Simulate early hydration before model reply Markdown has rendered
              return cb({ ok: true, conversationId: 'conv_hist_1', userTurnCount: 1, responseCount: 0, answerPreview: '', answerChars: 0, lastUserPrompt: 'Q1', phase: 'loading' });
            }
            return cb({ ok: true, conversationId: 'conv_hist_1', url: 'https://gemini.google.com/app/conv_hist_1', title: 'History Chat 1', userTurnCount: 1, responseCount: 1, answerPreview: 'Here is the final answer from history.', answerChars: 38, lastUserPrompt: 'Q1', phase: 'completed' });
          }
          cb({ ok: true });
        },
      },
      scripting: { executeScript: async () => [] },
    },
    WebSocket: function () {
      wsInstance = this;
      this.readyState = 1;
      this.send = (raw) => { sentMsgs.push(JSON.parse(raw)); };
      this.close = () => { this.readyState = 3; };
      setTimeout(() => this.onopen && this.onopen(), 10);
    },
    self: {},
  };
  ctx.WebSocket.OPEN = 1;
  ctx.WebSocket.CONNECTING = 0;
  ctx.self = ctx;
  vm.runInNewContext(wsSource, ctx);

  try {
    await new Promise((r) => setTimeout(r, 60));
    assert.ok(wsInstance && wsInstance.onmessage, 'bridge-ws WebSocket must initialize');
    wsInstance.onmessage({ data: JSON.stringify({ type: 'OPEN_CONVERSATION', target: '1', requestId: 'req_open_1' }) });

    const deadline = Date.now() + 4000;
    while (Date.now() < deadline && !sentMsgs.some((m) => m.type === 'CONVERSATION_OPENED' || m.type === 'COMMAND_ERROR')) {
      await new Promise((r) => setTimeout(r, 30));
    }

    const errMsg = sentMsgs.find((m) => m.type === 'COMMAND_ERROR');
    assert.equal(errMsg, undefined, 'OPEN_CONVERSATION must not emit COMMAND_ERROR: ' + JSON.stringify(errMsg));
    const opened = sentMsgs.find((m) => m.type === 'CONVERSATION_OPENED');
    assert.ok(opened, 'CONVERSATION_OPENED must be emitted');
    assert.equal(opened.ok, true);
    assert.equal(opened.lastReply, 'Here is the final answer from history.');
    assert.equal(opened.lastReplyChars, 38);
    assert.equal(opened.lastUserPrompt, 'Q1');
  } finally {
    for (const id of activeIntervals) clearInterval(id);
    for (const id of activeTimeouts) clearTimeout(id);
    if (wsInstance) wsInstance.close();
  }
}

// 8) Completed tool-call-card with static <svg> + "running" text must NOT hang, and progress must not leak model-thoughts
async function testStaticSvgToolCardAndThoughtProgressIsolation() {
  let listener = null;
  const resp = makeElement('model-response');
  const thoughtNode = makeElement('model-thoughts');
  thoughtNode.textContent = 'Show thinking Internal chain of thought';
  const staticSvg = makeElement('svg');
  const toolCard = makeElement('tool-call-card');
  toolCard.textContent = 'Completed: running pytest on repo';
  toolCard.querySelector = (sel) => (sel === 'svg' ? staticSvg : null);
  toolCard.querySelectorAll = () => [];

  resp.innerText = 'Show thinking Internal chain of thought\nCompleted: running pytest on repo';
  resp.querySelector = (sel) => {
    if (sel.includes('model-thoughts')) return thoughtNode;
    if (sel.includes('tool-call-card')) return toolCard;
    return null;
  };
  resp.querySelectorAll = (sel) => {
    if (sel === 'message-content, .model-response-text') return [];
    if (sel.includes('mat-progress-spinner') || sel.includes('mat-progress-bar')) return [];
    if (sel.includes('tool-call-card')) return [toolCard];
    return [];
  };
  resp.contains = (n) => n === toolCard || n === thoughtNode;

  const titleEl = makeElement('div');
  titleEl.cloneNode = () => ({
    textContent: 'Selected Chat Title',
    querySelectorAll: () => [{ remove() { this.removed = true; } }],
  });

  const ctx = {
    chrome: {
      runtime: {
        onMessage: { addListener(fn) { listener = fn; } },
        sendMessage() { return Promise.resolve(); },
      },
    },
    window: { getComputedStyle: (el) => el.style },
    document: {
      body: makeElement('body'),
      querySelectorAll(sel) {
        if (sel === 'model-response') return [resp];
        return [];
      },
      querySelector(sel) {
        if (sel.includes('conversation-title')) return titleEl;
        return null;
      },
    },
    location: { href: 'https://gemini.google.com/app/conv_iso_1', pathname: '/app/conv_iso_1' },
    Node: { ELEMENT_NODE: 1, TEXT_NODE: 3 },
    setTimeout,
  };
  vm.runInNewContext(source, ctx);

  const prog = await new Promise((resolve) => listener({ type: 'BRIDGE_CONVERSATION_PROGRESS', payload: { full: true } }, {}, resolve));
  assert.equal(prog.ok, true);
  assert.equal(prog.spinning, false, 'completed tool-call-card with static svg must not trigger spinning');
  assert.equal(prog.answerPreview, '', 'model-thoughts text must not leak into answerPreview when message-content is absent');
  assert.equal(prog.answerChars, 0);
  assert.equal(prog.title, 'Selected Chat Title');

  // Also test cloneNode path on model-response with clean answer text
  const clonedResp = makeElement('model-response');
  clonedResp.querySelectorAll = () => [];
  clonedResp.cloneNode = () => ({
    querySelectorAll: () => [],
    innerText: 'Clean fallback answer',
  });
  ctx.document.querySelectorAll = (sel) => (sel === 'model-response' ? [clonedResp] : []);
  const prog2 = await new Promise((resolve) => listener({ type: 'BRIDGE_CONVERSATION_PROGRESS', payload: { full: true } }, {}, resolve));
  assert.equal(prog2.answerPreview, 'Clean fallback answer');
}

// 9) Background inspection tab must not hijack active tab selection and failed open must not corrupt lastTabInfo
async function testInspectTabIsolationAndFailedOpenGuard() {
  const wsSource = fs.readFileSync(path.join(__dirname, '..', 'extension', 'src', 'background', 'bridge-ws.js'), 'utf8');
  let tabListeners = [];
  let wsInstance = null;
  const sentMsgs = [];
  const activeIntervals = new Set();
  const activeTimeouts = new Set();
  const ctxSetTimeout = (fn, ms) => {
    const id = setTimeout(fn, ms);
    if (id && typeof id.unref === 'function') id.unref();
    activeTimeouts.add(id);
    return id;
  };
  const ctxClearTimeout = (id) => { activeTimeouts.delete(id); clearTimeout(id); };
  const ctxSetInterval = (fn, ms) => {
    const id = setInterval(fn, ms);
    if (id && typeof id.unref === 'function') id.unref();
    activeIntervals.add(id);
    return id;
  };
  const ctxClearInterval = (id) => { activeIntervals.delete(id); clearInterval(id); };

  const tabsList = [{ id: 1, url: 'https://gemini.google.com/app/main_conv_1', active: true }];
  const ctx = {
    console: { log() {}, warn() {}, error() {} },
    setTimeout: ctxSetTimeout,
    clearTimeout: ctxClearTimeout,
    setInterval: ctxSetInterval,
    clearInterval: ctxClearInterval,
    Date, Promise, URL, Set, Map, Array, Object, String, Number, Boolean, RegExp, Math, Error, JSON,
    chrome: {
      runtime: {
        getManifest: () => ({ version: '1.3.19' }),
        onMessage: { addListener() {} },
        sendMessage() {},
        onStartup: { addListener() {} },
        onInstalled: { addListener() {} },
      },
      storage: { local: { get: async () => ({ gemini_bridge_settings: { token: 'tok' } }) }, onChanged: { addListener() {} } },
      alarms: { create() {}, onAlarm: { addListener() {} } },
      tabs: {
        onUpdated: {
          addListener(fn) { tabListeners.push(fn); },
          removeListener(fn) { tabListeners = tabListeners.filter((f) => f !== fn); },
        },
        query: async () => tabsList.slice(),
        create: async ({ url }) => {
          const created = { id: 99, url, status: 'complete', active: false };
          tabsList.push(created);
          setTimeout(() => {
            tabListeners.slice().forEach((fn) => fn(99, { status: 'complete', url }, created));
          }, 10);
          return created;
        },
        remove: async (id) => {
          const idx = tabsList.findIndex((t) => t.id === id);
          if (idx >= 0) tabsList.splice(idx, 1);
        },
        get: (id, cb) => {
          const found = tabsList.find((t) => t.id === id);
          cb(found || { id, status: 'complete', url: 'https://gemini.google.com/app/main_conv_1' });
        },
        update: async (id) => ({ id }),
        sendMessage: (id, msg, cb) => {
          if (msg.type === 'BRIDGE_LIST_CONVERSATIONS') {
            return cb({ ok: true, items: [{ id: 'conv_fail_1', title: 'Missing URL Chat', url: '' }] });
          }
          if (msg.type === 'BRIDGE_OPEN_CONVERSATION_CLICK') {
            return cb({ ok: false, error: 'click failed', url: 'https://gemini.google.com/app/main_conv_1' });
          }
          if (msg.type === 'BRIDGE_DOM_STATUS') {
            return cb({ ok: true, url: 'https://gemini.google.com/app/main_conv_1', editorReady: true, activeModel: 'Neon', chatMode: 'Task', userTurns: 1, conversationId: 'main_conv_1', conversationTitle: 'Main Chat', isNewChat: false });
          }
          if (msg.type === 'BRIDGE_CONVERSATION_PROGRESS') {
            return cb({ ok: true, conversationId: id === 99 ? 'temp_conv_99' : 'main_conv_1', title: id === 99 ? 'Temp Chat' : 'Main Chat', url: 'https://gemini.google.com/app/' + (id === 99 ? 'temp_conv_99' : 'main_conv_1'), userTurnCount: 1, responseCount: 1, answerPreview: 'ok', answerChars: 2, phase: 'completed' });
          }
          cb({ ok: true });
        },
      },
      scripting: { executeScript: async () => [] },
    },
    WebSocket: function () {
      wsInstance = this;
      this.readyState = 1;
      this.send = (raw) => { sentMsgs.push(JSON.parse(raw)); };
      this.close = () => { this.readyState = 3; };
      setTimeout(() => this.onopen && this.onopen(), 10);
    },
    self: {},
  };
  ctx.WebSocket.OPEN = 1;
  ctx.WebSocket.CONNECTING = 0;
  ctx.self = ctx;
  vm.runInNewContext(wsSource, ctx);

  try {
    await new Promise((r) => setTimeout(r, 60));
    // 1) Temp inspection tab must not alter active main tab state in hello
    wsInstance.onmessage({
      data: JSON.stringify({
        type: 'INSPECT_CONVERSATION_PROGRESS',
        target: 'https://gemini.google.com/app/temp_conv_99',
        requestId: 'req_insp_1',
      }),
    });
    const inspDeadline = Date.now() + 3000;
    while (Date.now() < inspDeadline && !sentMsgs.some((m) => m.requestId === 'req_insp_1')) {
      await new Promise((r) => setTimeout(r, 20));
    }
    const inspResp = sentMsgs.find((m) => m.requestId === 'req_insp_1');
    assert.ok(inspResp && inspResp.ok, 'temp inspection should succeed');
    assert.equal(tabsList.some((t) => t.id === 99), false, 'temp tab should be closed');

    // 2) Failed click open must keep lastTabInfo at Main Chat instead of corrupting it
    sentMsgs.length = 0;
    wsInstance.onmessage({
      data: JSON.stringify({ type: 'OPEN_CONVERSATION', target: '1', requestId: 'req_open_fail' }),
    });
    const openDeadline = Date.now() + 3000;
    while (Date.now() < openDeadline && !sentMsgs.some((m) => m.type === 'CONVERSATION_OPENED')) {
      await new Promise((r) => setTimeout(r, 20));
    }
    const opened = sentMsgs.find((m) => m.type === 'CONVERSATION_OPENED');
    assert.ok(opened && opened.ok === false, 'failed click open must report ok=false');
    assert.equal(opened.item.url, '');
    assert.equal(sentMsgs.some((m) => m.type === 'HELLO' && m.tab && m.tab.conversationTitle === 'Missing URL Chat'), false);
  } finally {
    for (const id of activeIntervals) clearInterval(id);
    for (const id of activeTimeouts) clearTimeout(id);
    if (wsInstance) wsInstance.close();
  }
}


// 10) Verify bridge-ws.js buffers TURN_DONE during WS disconnect, flushes on reconnect,
//     closes zombie WS on PONG timeout, and requests exact=true + hydration stability on OPEN_CONVERSATION
async function testWsStabilityAndExactOpen() {
  const wsCode = fs.readFileSync(path.join(__dirname, '..', 'extension', 'src', 'background', 'bridge-ws.js'), 'utf8');
  const sentMsgs = [];
  const wsSockets = [];
  const activeIntervals = [];
  const activeTimeouts = [];
  const onMessageListeners = [];
  let progCallCount = 0;
  let sawExactFlag = false;
  let sessionStore = {};

  function FakeWebSocket(url) {
    this.url = url;
    this.readyState = 1; // OPEN
    this.closed = false;
    this.send = (raw) => {
      if (this.readyState !== 1) throw new Error('not open');
      sentMsgs.push(JSON.parse(raw));
    };
    this.close = () => {
      if (this.closed) return;
      this.closed = true;
      this.readyState = 3;
      if (typeof this.onclose === 'function') this.onclose();
    };
    wsSockets.push(this);
    const self = this;
    const tid = setTimeout(() => {
      if (!self.closed && typeof self.onopen === 'function') self.onopen();
    }, 5);
    activeTimeouts.push(tid);
  }
  FakeWebSocket.CONNECTING = 0;
  FakeWebSocket.OPEN = 1;
  FakeWebSocket.CLOSED = 3;

  const sandbox = {
    console,
    URL,
    URLSearchParams,
    WebSocket: FakeWebSocket,
    setTimeout: (fn, ms) => {
      const id = setTimeout(fn, ms);
      activeTimeouts.push(id);
      return id;
    },
    clearTimeout,
    setInterval: (fn, ms) => {
      const id = setInterval(fn, ms);
      activeIntervals.push(id);
      return id;
    },
    clearInterval,
    GEMINI_BRIDGE_BOOTSTRAP: { wsUrl: 'ws://127.0.0.1:18765/ws/extension', token: 'tok', profileId: 'default' },
    chrome: {
      storage: {
        local: { get: async () => ({}), set: async () => {} },
        session: {
          get: async (keys) => Object.assign({}, sessionStore),
          set: async (obj) => { Object.assign(sessionStore, obj); },
        },
      },
      alarms: { create: () => {}, onAlarm: { addListener: () => {} } },
      runtime: {
        lastError: null,
        getManifest: () => ({ version: '1.5.0' }),
        onMessage: { addListener: (fn) => onMessageListeners.push(fn) },
        onStartup: { addListener: () => {} },
        onInstalled: { addListener: () => {} },
      },
      tabs: {
        onUpdated: { addListener: () => {}, removeListener: () => {} },
        query: async () => [{ id: 55, active: true, status: 'complete', url: 'https://gemini.google.com/app/conv_old' }],
        get: (id, cb) => cb({ id, active: true, status: 'complete', url: 'https://gemini.google.com/app/conv_new' }),
        update: async () => ({ id: 55, status: 'complete', url: 'https://gemini.google.com/app/conv_new' }),
        sendMessage: (tabId, msg, cb) => {
          if (msg.type === 'BRIDGE_DOM_STATUS') {
            return cb({ ok: true, editorReady: true, url: 'https://gemini.google.com/app/conv_old', conversationId: 'conv_old', conversationTitle: 'Old', isNewChat: false });
          }
          if (msg.type === 'BRIDGE_LIST_CONVERSATIONS') {
            return cb({
              ok: true,
              items: [{ id: 'conv_new', title: 'Exact History Chat', url: 'https://gemini.google.com/app/conv_new', active: false }],
            });
          }
          if (msg.type === 'BRIDGE_CONVERSATION_PROGRESS') {
            if (msg.payload && msg.payload.exact === true) sawExactFlag = true;
            progCallCount++;
            if (progCallCount === 1) {
              // Still hydrating: partial answer
              return cb({ ok: true, conversationId: 'conv_new', url: 'https://gemini.google.com/app/conv_new', title: 'Exact History Chat', userTurnCount: 1, responseCount: 1, answerPreview: 'Partial...', answerChars: 10, lastUserPrompt: 'Multi\nLine\nPrompt', phase: 'completed' });
            }
            // Stabilized full answer
            return cb({ ok: true, conversationId: 'conv_new', url: 'https://gemini.google.com/app/conv_new', title: 'Exact History Chat', userTurnCount: 1, responseCount: 1, answerPreview: 'Partial... Complete exact answer!', answerChars: 33, lastUserPrompt: 'Multi\nLine\nPrompt', phase: 'completed' });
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
    assert.ok(wsSockets.length >= 1, 'initial WS connected');
    const firstSock = wsSockets[0];

    // 1) OPEN_CONVERSATION must pass exact=true, wait for stabilized full answer, and persist list
    firstSock.onmessage({
      data: JSON.stringify({ type: 'OPEN_CONVERSATION', target: '1', requestId: 'req_exact_1' }),
    });
    const deadline = Date.now() + 5000;
    while (Date.now() < deadline && !sentMsgs.some((m) => m.type === 'CONVERSATION_OPENED' && m.requestId === 'req_exact_1')) {
      await new Promise((r) => setTimeout(r, 25));
    }
    const opened = sentMsgs.find((m) => m.type === 'CONVERSATION_OPENED' && m.requestId === 'req_exact_1');
    assert.ok(opened && opened.ok === true, 'OPEN_CONVERSATION should succeed');
    assert.equal(sawExactFlag, true, 'OPEN_CONVERSATION must request exact=true');
    assert.equal(opened.lastReply, 'Partial... Complete exact answer!', 'must wait for hydration stabilization');
    assert.equal(opened.lastUserPrompt, 'Multi\nLine\nPrompt', 'must preserve multiline prompt');
    assert.ok(Array.isArray(sessionStore.gwb_last_conversations) && sessionStore.gwb_last_conversations.length === 1);

    // 2) Zombie WS heartbeat watchdog closes stale socket
    const alive = sandbox.GeminiBridgeWS.checkHeartbeatHealth(Date.now() + 60000);
    assert.equal(alive, false, 'stale WS must be closed by heartbeat watchdog');
    assert.equal(firstSock.closed, true, 'first socket must be closed');

    // 3) TURN_DONE emitted while WS is disconnected must be buffered and flushed after reconnect
    sentMsgs.length = 0;
    const listener = onMessageListeners[0];
    listener(
      { type: 'BRIDGE_EVENT', event: { type: 'TURN_DONE', turnId: 'turn_buf_1', finalText: 'Buffered reply' } },
      { tab: { id: 55, url: 'https://gemini.google.com/app/conv_new' } },
      () => {}
    );
    assert.equal(sandbox.GeminiBridgeWS.getPendingEventCount(), 1, 'TURN_DONE should be buffered while disconnected');

    const flushDeadline = Date.now() + 3000;
    while (Date.now() < flushDeadline && !sentMsgs.some((m) => m.type === 'TURN_DONE' && m.turnId === 'turn_buf_1')) {
      await new Promise((r) => setTimeout(r, 25));
    }
    const flushed = sentMsgs.find((m) => m.type === 'TURN_DONE' && m.turnId === 'turn_buf_1');
    assert.ok(flushed && flushed.finalText === 'Buffered reply', 'buffered TURN_DONE must flush on reconnect');
    assert.equal(sandbox.GeminiBridgeWS.getPendingEventCount(), 0);
  } finally {
    for (const id of activeIntervals) clearInterval(id);
    for (const id of activeTimeouts) clearTimeout(id);
    for (const s of wsSockets) { try { s.close(); } catch (e) {} }
  }
}


async function testStaleConfirmationCardIgnoredAfterAlwaysAllowReply() {
  let listener = null;
  const chrome = {
    runtime: {
      onMessage: { addListener(fn) { listener = fn; } },
      sendMessage(_msg, cb) { if (cb) cb({}); },
      lastError: null,
    },
    storage: { local: { get(_k, cb) { cb({}); }, set(_d, cb) { if (cb) cb(); } } },
  };

  // Turn 1: original user prompt + model response containing a confirmation card that stayed in DOM
  // Turn 2: user clicked "始终允许" (rendered as a new user-query) + final completed model response
  const u1 = Object.assign(makeElement('user-query'), { innerText: '优化 CLI 输出', textContent: '优化 CLI 输出' });
  const u2 = Object.assign(makeElement('user-query'), { innerText: '始终允许', textContent: '始终允许' });

  const allowBtn1 = Object.assign(makeElement('button'), { innerText: '不允许', textContent: '不允许' });
  const allowBtn2 = Object.assign(makeElement('button'), { innerText: '始终允许', textContent: '始终允许' });

  const resp1 = Object.assign(makeElement('model-response'), { querySelector() { return null; }, querySelectorAll() { return []; } });
  const mdNode = Object.assign(makeElement('div'), {
    innerText: '已完成 CLI 输出优化',
    textContent: '已完成 CLI 输出优化',
    querySelectorAll() { return []; },
  });
  const resp2 = Object.assign(makeElement('model-response'), {
    innerText: '已完成 CLI 输出优化',
    querySelector(sel) {
      if (sel === '.markdown' || sel.includes('.markdown')) return mdNode;
      return null;
    },
    querySelectorAll(sel) {
      if (sel.includes('.markdown')) return [mdNode];
      return [];
    },
  });

  const staleCard = Object.assign(makeElement('remy-confirmation-card-v2'), {
    textContent: 'Gembridge 要允许 Gemini 使用“Run Shell Command (Opt-In)”吗？ 不允许 允许一次 始终允许',
    closest(sel) {
      if (sel.includes('model-response')) return resp1;
      return null;
    },
    querySelectorAll(sel) {
      if (sel.includes('button')) return [allowBtn1, allowBtn2];
      return [];
    },
    compareDocumentPosition(other) {
      if (other === u2 || other === resp2) return 4; // DOCUMENT_POSITION_FOLLOWING
      return 0;
    },
  });

  const context = {
    window: { getComputedStyle: (el) => el.style },
    console,
    chrome,
    document: {
      title: 'Gemini - CLI 优化',
      body: makeElement('body'),
      querySelectorAll(sel) {
        if (sel === 'model-response') return [resp1, resp2];
        if (sel.includes('user-query')) return [u1, u2];
        if (sel.includes('remy-confirmation-card-v2')) return [staleCard];
        return [];
      },
      querySelector() { return null; },
    },
    location: { href: 'https://gemini.google.com/app/staleconf123', pathname: '/app/staleconf123' },
    Node: { ELEMENT_NODE: 1, TEXT_NODE: 3, DOCUMENT_POSITION_FOLLOWING: 4 },
    setTimeout,
  };
  vm.runInNewContext(source, context);

  const res = await new Promise((resolve) => listener({ type: 'BRIDGE_CONVERSATION_PROGRESS', payload: {} }, {}, resolve));
  assert.equal(res.ok, true);
  assert.equal(res.activeConfirmationCards, 0, 'historical confirmation card from earlier turn must be ignored');
  assert.equal(res.confirmationCards.length, 0);
  assert.equal(res.phase, 'completed', 'completed turn after 始终允许 must not be stuck in waiting_approval');
  assert.equal(res.isGenerating, false);

  // Same-turn stale card: confirmation card appears inside resp2 BEFORE a completed message-content
  const sameTurnCard = Object.assign(makeElement('remy-confirmation-card-v2'), {
    textContent: 'Gembridge 要允许吗？ 不允许 始终允许',
    closest(sel) {
      if (sel.includes('model-response')) return resp2;
      return null;
    },
    querySelectorAll(sel) {
      if (sel.includes('button')) return [allowBtn1, allowBtn2];
      return [];
    },
    compareDocumentPosition(other) {
      if (other === mdNode) return 4;
      return 0;
    },
  });
  context.document.querySelectorAll = function (sel) {
    if (sel === 'model-response') return [resp2];
    if (sel.includes('user-query')) return [u1];
    if (sel.includes('remy-confirmation-card-v2')) return [sameTurnCard];
    return [];
  };
  const res2 = await new Promise((resolve) => listener({ type: 'BRIDGE_CONVERSATION_PROGRESS', payload: {} }, {}, resolve));
  assert.equal(res2.activeConfirmationCards, 0, 'card followed by non-empty answer in same turn must be ignored');
  assert.equal(res2.phase, 'completed');
  assert.equal(res2.isGenerating, false);
}

async function testListConversationsExpandsWhenOnlyCurrentLinkVisible() {
  let listener = null;
  let sidebarOpen = false;
  const curLink = Object.assign(makeElement('a'), {
    textContent: 'AI游戏开发引擎推荐',
    attrs: { href: '/app/curconv1234' },
    getAttribute(k) { return this.attrs[k] || null; },
    cloneNode() {
      return { textContent: this.textContent, querySelectorAll() { return []; } };
    },
  });
  const histRow1 = Object.assign(makeElement('div'), {
    textContent: 'CLI 视觉重构讨论',
    getBoundingClientRect() { return { left: 20, top: 80, width: 220, height: 36 }; },
    cloneNode() { return { textContent: this.textContent, querySelectorAll() { return []; } }; },
    matches() { return false; },
    querySelector() { return null; },
  });
  const histRow2 = Object.assign(makeElement('div'), {
    textContent: 'Python 异步并发排查',
    getBoundingClientRect() { return { left: 20, top: 120, width: 220, height: 36 }; },
    cloneNode() { return { textContent: this.textContent, querySelectorAll() { return []; } }; },
    matches() { return false; },
    querySelector() { return null; },
  });
  const menuBtn = Object.assign(makeElement('button'), {
    attrs: { 'aria-label': 'Main menu', 'aria-expanded': 'false' },
    getAttribute(k) { return this.attrs[k] || null; },
    dispatchEvent() {
      sidebarOpen = true;
      this.attrs['aria-expanded'] = 'true';
      return true;
    },
    click() {
      sidebarOpen = true;
      this.attrs['aria-expanded'] = 'true';
    },
  });

  const context = {
    window: { getComputedStyle: (el) => el.style },
    console,
    URL,
    MouseEvent: function MouseEvent(t) { this.type = t; },
    PointerEvent: function PointerEvent(t) { this.type = t; },
    chrome: {
      runtime: {
        onMessage: { addListener(fn) { listener = fn; } },
        sendMessage() { return Promise.resolve(); },
      },
    },
    document: {
      title: 'Gemini - AI游戏开发引擎推荐',
      body: makeElement('body'),
      querySelectorAll(sel) {
        if (sel === 'a[href*="/app/"]') return [curLink];
        if (sel.includes('[data-test-id="conversation"]')) return sidebarOpen ? [histRow1, histRow2] : [];
        return [];
      },
      querySelector(sel) {
        if (sel.includes('side-nav-menu-button')) return menuBtn;
        return null;
      },
    },
    location: { href: 'https://gemini.google.com/app/curconv1234', pathname: '/app/curconv1234', origin: 'https://gemini.google.com' },
    Node: { ELEMENT_NODE: 1, TEXT_NODE: 3, DOCUMENT_POSITION_FOLLOWING: 4 },
    setTimeout,
  };
  vm.runInNewContext(source, context);

  const res = await new Promise((resolve) => listener({ type: 'BRIDGE_LIST_CONVERSATIONS' }, {}, resolve));
  assert.equal(res.ok, true);
  assert.equal(sidebarOpen, true, 'must expand collapsed sidebar when only 1 current chat link is visible');
  assert.equal(res.items.length, 3, 'must return current chat plus expanded sidebar history rows');
  assert.equal(res.items[0].title, 'AI游戏开发引擎推荐');
  assert.equal(res.items[1].title, 'CLI 视觉重构讨论');
  assert.equal(res.items[2].title, 'Python 异步并发排查');
}


async function testDedupeRepeatedUserPromptsAllWebVariants() {
  const userQueries = [
    // 1) @mention dropped in second paragraph
    { innerText: '@Gembridge 提交并推送吧\n\nGembridge 提交并推送吧' },
    // 2) @mention dropped AND glued directly with no newline
    { innerText: '@Gembridge 帮我优化本地~/gemini-web-bridge-cli项目Gembridge 帮我优化本地~/gemini-web-bridge-cli项目' },
    // 3) Truncated single-line preview ending with ellipsis + full multi-line copy (odd paragraph count)
    { innerText: '我退出，用launch_all重启了，但是还是只有一条：❯ /history Gemini 网页端最近历史会话： AI游戏开发引擎推荐 输入 /history <序号> （例如 …\n\n我退出，用launch_all重启了，但是还是只有一条：❯ /history\n\nGemini 网页端最近历史会话：\n\nAI游戏开发引擎推荐\n\n输入 /history <序号> （例如 /history 2）即可切换。' },
    // 4) Glued truncated preview ending with ellipsis + full copy (no newline separator)
    { innerText: '好，接下来的问题：回复里边顺序错了，这是cli上的显示：始终允许\n\n✦ Thought · 2…好，接下来的问题：回复里边顺序错了，这是cli上的显示：始终允许\n\n✦ Thought · 27 steps\n已完成优化。' },
    // 5) Multi-line copy glued directly to collapsed single-line copy
    { innerText: '用/history命令看不到所有历史消息了，只剩下一条❯ /history\n\nGemini 网页端最近历史会话：\n\nAI游戏开发引擎推荐 (当前)用/history命令看不到所有历史消息了，只剩下一条❯ /historyGemini 网页端最近历史会话：AI游戏开发引擎推荐 (当前)' },
    // 6) Legitimate non-duplicate prompt containing ellipsis in the middle must stay intact
    { innerText: '如果文件不存在…请直接报错并退出，不要创建空文件。' },
  ];
  const resps = userQueries.map((_, i) => ({
    querySelector: () => null,
    querySelectorAll: () => [],
    innerText: 'Reply ' + (i + 1),
  }));

  let listener = null;
  const sandbox = {
    window: {
      __GWB_DOM_INSTALLED__: false,
      addEventListener: () => {},
      getComputedStyle: () => ({ display: 'block', visibility: 'visible', opacity: '1' }),
    },
    location: { href: 'https://gemini.google.com/app/dedupe_test_conv' },
    document: {
      title: 'Dedupe Test',
      querySelector: () => null,
      querySelectorAll: (sel) => {
        if (sel.includes('user-query')) return userQueries;
        if (sel === 'model-response') return resps;
        return [];
      },
    },
    chrome: {
      runtime: {
        onMessage: { addListener: (fn) => { listener = fn; } },
        sendMessage: () => {},
      },
    },
    Node: { TEXT_NODE: 3, ELEMENT_NODE: 1 },
    MutationObserver: function () { this.observe = () => {}; this.disconnect = () => {}; },
    setTimeout,
    clearTimeout,
    console,
  };
  sandbox.self = sandbox;
  sandbox.globalThis = sandbox;
  const domCode = fs.readFileSync(path.join(__dirname, '..', 'extension', 'src', 'content', 'bridge-dom.js'), 'utf8');
  vm.runInNewContext(domCode, sandbox, { filename: 'bridge-dom.js' });

  const snap = await new Promise((resolve) =>
    listener({ type: 'BRIDGE_GET_CONVERSATION_PROGRESS', includeTurns: true, exact: true }, {}, resolve)
  );
  assert.equal(snap.ok, true);
  assert.equal(snap.turns.length, 6);
  assert.equal(snap.turns[0].userPrompt, '@Gembridge 提交并推送吧');
  assert.equal(snap.turns[1].userPrompt, '@Gembridge 帮我优化本地~/gemini-web-bridge-cli项目');
  assert.equal(
    snap.turns[2].userPrompt,
    '我退出，用launch_all重启了，但是还是只有一条：❯ /history\n\nGemini 网页端最近历史会话：\n\nAI游戏开发引擎推荐\n\n输入 /history <序号> （例如 /history 2）即可切换。'
  );
  assert.equal(
    snap.turns[3].userPrompt,
    '好，接下来的问题：回复里边顺序错了，这是cli上的显示：始终允许\n\n✦ Thought · 27 steps\n已完成优化。'
  );
  assert.equal(
    snap.turns[4].userPrompt,
    '用/history命令看不到所有历史消息了，只剩下一条❯ /history\n\nGemini 网页端最近历史会话：\n\nAI游戏开发引擎推荐 (当前)'
  );
  assert.equal(
    snap.turns[5].userPrompt,
    '如果文件不存在…请直接报错并退出，不要创建空文件。'
  );
}


async function testFallbackRejectsNeonThinkingTrajectoryLeak() {
  const userQueries = [{ innerText: '帮我审查代码' }, { innerText: '继续检查' }];
  const resps = [
    {
      querySelector: () => null,
      querySelectorAll: () => [],
      innerText: 'Finished thinking 查看项目的本地文件以优化输出格式Gembridge检查目录',
    },
    {
      querySelector: () => null,
      querySelectorAll: () => [],
      innerText: 'Thinking it through… 扩展工具读取浏览器桥接源码',
    },
  ];
  let listener = null;
  const sandbox = {
    window: {
      __GWB_DOM_INSTALLED__: false,
      addEventListener: () => {},
      getComputedStyle: () => ({ display: 'block', visibility: 'visible', opacity: '1' }),
    },
    location: { href: 'https://gemini.google.com/app/neon_leak_conv' },
    document: {
      title: 'Neon Leak Test',
      querySelector: () => null,
      querySelectorAll: (sel) => {
        if (sel.includes('user-query')) return userQueries;
        if (sel === 'model-response') return resps;
        return [];
      },
    },
    chrome: {
      runtime: {
        onMessage: { addListener: (fn) => { listener = fn; } },
        sendMessage: () => {},
      },
    },
    Node: { TEXT_NODE: 3, ELEMENT_NODE: 1 },
    MutationObserver: function () { this.observe = () => {}; this.disconnect = () => {}; },
    setTimeout,
    clearTimeout,
    console,
  };
  sandbox.self = sandbox;
  sandbox.globalThis = sandbox;
  const domCode = fs.readFileSync(path.join(__dirname, '..', 'extension', 'src', 'content', 'bridge-dom.js'), 'utf8');
  vm.runInNewContext(domCode, sandbox, { filename: 'bridge-dom.js' });

  const snap = await new Promise((resolve) =>
    listener({ type: 'BRIDGE_GET_CONVERSATION_PROGRESS', includeTurns: true, exact: true }, {}, resolve)
  );
  assert.equal(snap.ok, true);
  assert.equal(snap.turns[0].assistantReply, '', 'Finished thinking trajectory must not leak into assistantReply');
  assert.equal(snap.turns[1].assistantReply, '', 'Thinking it through trajectory must not leak into assistantReply');
  assert.equal(snap.answerPreview, '', 'answerPreview must not contain thinking trajectory');
}

(async () => {
  await testEarlyCancelBeforeSend();
  await testLateReflowBeforeTurnDone();
  await testGeneratedFileDiscovery();
  await testConversationProgressInspection();
  await testConfirmationAndToolHandoffWaitsForCompletion();
  await testOpenConversationHydratesLastReply();
  await testStaticSvgToolCardAndThoughtProgressIsolation();
  await testInspectTabIsolationAndFailedOpenGuard();
  await testWsStabilityAndExactOpen();
  await testStaleConfirmationCardIgnoredAfterAlwaysAllowReply();
  await testListConversationsExpandsWhenOnlyCurrentLinkVisible();
  await testDedupeRepeatedUserPromptsAllWebVariants();
  await testFallbackRejectsNeonThinkingTrajectoryLeak();
})().catch((err) => {
  console.error(err);
  process.exit(1);
});

// Focused regression tests for the extension audit findings.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = path.join(__dirname, '..');
const parserSource = fs.readFileSync(path.join(root, 'extension', 'src', 'shared', 'rpc-parser.js'), 'utf8');
const netSource = fs.readFileSync(path.join(root, 'extension', 'src', 'content', 'net-observer.js'), 'utf8');
const parser = require(path.join(root, 'extension', 'src', 'shared', 'rpc-parser.js'));

function loadNetContext() {
  const posted = [];
  function FakeXhr() {
    this._listeners = Object.create(null);
    this.responseText = '';
    this.status = 200;
  }
  FakeXhr.prototype.open = function () {};
  FakeXhr.prototype.setRequestHeader = function () {};
  FakeXhr.prototype.send = function () {};
  FakeXhr.prototype.addEventListener = function (name, fn) {
    (this._listeners[name] || (this._listeners[name] = [])).push(fn);
  };
  FakeXhr.prototype.removeEventListener = function (name, fn) {
    const arr = this._listeners[name] || [];
    const idx = arr.indexOf(fn);
    if (idx >= 0) arr.splice(idx, 1);
  };
  FakeXhr.prototype.dispatch = function (name) {
    (this._listeners[name] || []).slice().forEach((fn) => fn.call(this, { type: name }));
  };
  const ctx = {
    console, URL, Object, String, Date, Math, JSON, Promise,
    setTimeout() { return 1; },
    TextDecoder,
    location: { origin: 'https://gemini.google.com' },
    addEventListener() {},
    postMessage(msg) { posted.push(msg); },
    XMLHttpRequest: FakeXhr,
  };
  ctx.window = ctx;
  ctx.globalThis = ctx;
  vm.runInNewContext(netSource, ctx, { filename: 'net-observer.js' });
  return { ctx, FakeXhr, posted };
}

// M11: XHR timeout must close the stream (and release pending stream count).
function testXhrTimeoutClosesStream() {
  const { FakeXhr, posted } = loadNetContext();
  const xhr = new FakeXhr();
  xhr.open('POST', 'https://gemini.google.com/_/BardChatUi/data/assistant.lamda.BardFrontendService/StreamGenerate?rpcids=abc');
  xhr.responseText = 'data: {"wrb.fr":';
  xhr.send('at=at_wiz_1');
  assert.equal(posted.filter((m) => m.event === 'net_start' && m.isGenStream).length, 1);
  xhr.dispatch('timeout');
  const end = [...posted].reverse().find((m) => m.event === 'net_error');
  assert.ok(end, 'timeout must end the stream');
  assert.equal(end.activeStreams, 0, 'timeout must release the active stream');
}

// M12: a huge chunk must not be silently truncated before complete lines are parsed.
function testLargeChunkParsesCompleteLines() {
  const decoder = parser.createStreamFrameDecoder();
  const firstLine = JSON.stringify(['wrb.fr', 'rpc', 'x'.repeat(9 * 1024 * 1024)]);
  const frames = decoder.push(firstLine + '\n\n');
  assert.ok(Array.isArray(frames) && frames.length >= 1, 'complete first line must be decoded even in a >8MB chunk');
  assert.equal(frames[0][2].length, 9 * 1024 * 1024);
}

// M13: account prefix must survive all URL shapes commonly seen in Chrome.
function testAccountPrefixUrls() {
  assert.equal(parser.extractAccountPrefix('https://gemini.google.com/u/2/app'), '/u/2');
  assert.equal(parser.extractAccountPrefix('https://gemini.google.com/u/2/app?x=1'), '/u/2');
  assert.equal(parser.extractAccountPrefix('https://gemini.google.com/u/2/'), '/u/2');
  assert.equal(parser.extractAccountPrefix('https://gemini.google.com/u/2#chat'), '/u/2');
  assert.equal(parser.extractAccountPrefix('https://gemini.google.com/app'), '');
}

// H7: file:// URLs must escape spaces, #, ?, and backslash path segments.
function testFileUrlEscaping() {
  const lines = fs.readFileSync(path.join(root, 'extension', 'src', 'background', 'bridge-ws.js'), 'utf8').split('\n');
  const start = lines.findIndex((l) => l.includes('function buildLocalFileUrl'));
  assert.ok(start >= 0, 'buildLocalFileUrl helper must exist');
  let depth = 0;
  let end = start;
  for (; end < lines.length; end++) {
    for (const ch of lines[end]) {
      if (ch === '{') depth++;
      if (ch === '}') depth--;
    }
    if (end > start && depth === 0) break;
  }
  const helper = lines.slice(start, end + 1).join('\n');
  const sandbox = { encodeURIComponent };
  vm.runInNewContext(helper + '\nthis.build = buildLocalFileUrl;', sandbox);
  const url = sandbox.build('C:\\Users\\Ada\\my #1 report.txt');
  assert.equal(url, 'file:///C:/Users/Ada/my%20%231%20report.txt');
  assert.equal(sandbox.build('/tmp/a?b.txt'), 'file:///tmp/a%3Fb.txt');
}

// H5: stale socket callbacks must not mutate the current connection state.
function testStaleSocketCallbacksIgnored() {
  const source = fs.readFileSync(path.join(root, 'extension', 'src', 'background', 'bridge-ws.js'), 'utf8');
  const callbacks = ['sock.onopen', 'sock.onmessage', 'sock.onerror', 'sock.onclose'];
  for (const prefix of callbacks) {
    const marker = source.indexOf(prefix + ' = function');
    assert.ok(marker >= 0, prefix + ' must exist');
    const body = source.slice(marker, marker + 120);
    assert.match(body, /ws !== sock/, prefix + ' must ignore stale sockets');
  }
}

const tests = [
  ['XHR timeout ends stream', testXhrTimeoutClosesStream],
  ['large frame chunk', testLargeChunkParsesCompleteLines],
  ['account prefix URLs', testAccountPrefixUrls],
  ['local file URL escaping', testFileUrlEscaping],
  ['stale socket callbacks', testStaleSocketCallbacksIgnored],
];
for (const [name, fn] of tests) {
  fn();
  console.log('PASS ' + name);
}
console.log('all audit extension checks passed');

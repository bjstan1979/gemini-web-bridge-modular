/*
 * Read-only MAIN-world network observer for gemini.google.com.
 *
 * Observes Gemini's own streaming generation endpoints (StreamGenerate / BardChatUi)
 * without mutating requests or responses, parses raw StreamGenerate frames directly
 * into cumulative Markdown + thinking traces (zero DOM scraping), and captures
 * WIZ_global_data session tokens (SNlM0e / bl / f.sid) for batchexecute RPC reads.
 */
(function (root) {
  'use strict';

  if (root.__GWB_NET_OBSERVER_INSTALLED__) return;
  root.__GWB_NET_OBSERVER_INSTALLED__ = true;

  const SOURCE_TAG = 'gwb-net-observer';
  const STREAM_URL_RE = /(?:StreamGenerate|BardChatUi\/data\/assistant\.lamda\.BardFrontendService\/StreamGenerate|\/_\/BardChatUi\/data\/batchexecute)/i;
  const GEN_URL_RE = /StreamGenerate/i;
  const BATCH_URL_RE = /\/_\/BardChatUi\/data\/batchexecute/i;

  let activeStreams = 0;
  let activeRpcCount = 0;
  let lastStreamEndedAt = 0;
  let cachedSessionMeta = { at: '', bl: '', fSid: '' };

  function getParser() {
    return root.GWB_RPC_PARSER || null;
  }

  function emit(event, extra) {
    try {
      const origin = (root.location && root.location.origin && root.location.origin !== 'null')
        ? root.location.origin
        : '';
      // Never broadcast session metadata (SNlM0e) to wildcard '*'
      if (!origin && event === 'net_session_meta') return;
      const targetOrigin = origin || '*';
      root.postMessage(Object.assign({
        source: SOURCE_TAG,
        event: event,
        activeStreams: activeStreams,
        activeRpcCount: activeRpcCount,
        lastStreamEndedAt: lastStreamEndedAt,
        ts: Date.now()
      }, extra || {}), targetOrigin);
    } catch (e) { /* ignore cross-origin or detached window errors */ }
  }

  function readWizSessionMeta() {
    try {
      const wiz = root.WIZ_global_data;
      if (wiz && typeof wiz === 'object') {
        if (typeof wiz.SNlM0e === 'string' && wiz.SNlM0e) cachedSessionMeta.at = wiz.SNlM0e;
        if (typeof wiz.cfb2h === 'string' && wiz.cfb2h) cachedSessionMeta.bl = wiz.cfb2h;
        if (typeof wiz.FdrFJe === 'string' && wiz.FdrFJe) cachedSessionMeta.fSid = wiz.FdrFJe;
      }
    } catch (e) { /* ignore */ }
    return Object.assign({}, cachedSessionMeta);
  }

  function captureMetaFromRequest(url, body) {
    let changed = false;
    try {
      const u = new URL(url, (root.location && root.location.origin) || 'https://gemini.google.com');
      const bl = u.searchParams.get('bl');
      const fSid = u.searchParams.get('f.sid');
      if (bl && bl !== cachedSessionMeta.bl) { cachedSessionMeta.bl = bl; changed = true; }
      if (fSid && fSid !== cachedSessionMeta.fSid) { cachedSessionMeta.fSid = fSid; changed = true; }
    } catch (e) { /* ignore */ }
    if (typeof body === 'string' && body.indexOf('at=') !== -1) {
      const m = body.match(/(?:^|&)at=([^&]+)/);
      if (m && m[1]) {
        try {
          const decoded = decodeURIComponent(m[1]);
          if (decoded && decoded !== cachedSessionMeta.at) {
            cachedSessionMeta.at = decoded;
            changed = true;
          }
        } catch (e) { /* ignore */ }
      }
    }
    if (changed) {
      emit('net_session_meta', { meta: Object.assign({}, cachedSessionMeta) });
    }
  }

  // Respond to isolated content script requests for fresh WIZ_global_data session tokens
  if (typeof root.addEventListener === 'function') {
    root.addEventListener('message', function (ev) {
      if (!ev || ev.source !== root || !ev.data) return;
      if (root.location && root.location.origin && root.location.origin !== 'null' && ev.origin && ev.origin !== root.location.origin) return;
      if (ev.data.source === 'gwb-bridge-dom' && ev.data.type === 'gwb-net-rpc-meta-req') {
        const meta = readWizSessionMeta();
        emit('net_session_meta', { meta: meta, requestId: ev.data.requestId || '' });
      }
    });
  }

  // Proactively broadcast session meta once WIZ_global_data hydrates
  setTimeout(function () {
    const meta = readWizSessionMeta();
    if (meta.at) emit('net_session_meta', { meta: meta });
  }, 1200);

  function extractUrl(input) {
    if (!input) return '';
    if (typeof input === 'string') return input;
    if (typeof input.url === 'string') return input.url;
    try { return String(input); } catch (e) { return ''; }
  }

  function createStreamAccumulator() {
    const parser = getParser();
    const decoder = (parser && typeof parser.createStreamFrameDecoder === 'function')
      ? parser.createStreamFrameDecoder()
      : null;
    let bestText = '';
    let bestThought = '';
    let convId = '';
    let hasParsedPayload = false;
    let lastEmitAt = 0;

    function feedText(chunkText, isFinal) {
      if (!decoder || !parser) return;
      const frames = decoder.push(chunkText, !!isFinal);
      let updated = false;
      for (let i = 0; i < frames.length; i++) {
        const wrbs = parser.extractWrbPayloads(frames[i]);
        for (let w = 0; w < wrbs.length; w++) {
          const snap = parser.extractStreamTurnSnapshot(wrbs[w].payload);
          if (!snap) continue;
          if (snap.conversationId) convId = snap.conversationId;
          if (snap.text && snap.text !== bestText) {
            bestText = snap.text;
            hasParsedPayload = true;
            updated = true;
          }
          if (snap.thought && snap.thought !== bestThought) {
            bestThought = snap.thought;
            hasParsedPayload = true;
            updated = true;
          }
        }
      }
      const now = Date.now();
      if (updated && (isFinal || now - lastEmitAt >= 40)) {
        lastEmitAt = now;
        emit('net_payload', {
          isGenStream: true,
          text: bestText,
          thought: bestThought,
          conversationId: convId
        });
      }
    }

    function summary() {
      return {
        hasParsedPayload: hasParsedPayload,
        finalText: bestText,
        finalThought: bestThought,
        conversationId: convId
      };
    }

    return { feedText: feedText, summary: summary };
  }

  // 1) Observe window.fetch (read-only tee on streaming bodies)
  if (typeof root.fetch === 'function') {
    const origFetch = root.fetch;
    root.fetch = function (input, init) {
      const url = extractUrl(input);
      const isTracked = STREAM_URL_RE.test(url);
      if (!isTracked) {
        return origFetch.apply(this, arguments);
      }

      if (BATCH_URL_RE.test(url) || GEN_URL_RE.test(url)) {
        captureMetaFromRequest(url, init && init.body);
      }

      const isGenStream = GEN_URL_RE.test(url);
      if (isGenStream) {
        activeStreams++;
      } else {
        activeRpcCount++;
      }
      emit('net_start', { isGenStream: isGenStream, url: url.slice(0, 180) });

      let settled = false;
      const markDone = function (evName, extra) {
        if (settled) return;
        settled = true;
        if (isGenStream) {
          activeStreams = Math.max(0, activeStreams - 1);
          lastStreamEndedAt = Date.now();
        } else {
          activeRpcCount = Math.max(0, activeRpcCount - 1);
        }
        emit(evName, Object.assign({ isGenStream: isGenStream, url: url.slice(0, 180) }, extra || {}));
      };

      let promise;
      try {
        promise = origFetch.apply(this, arguments);
      } catch (err) {
        markDone('net_error');
        throw err;
      }

      return promise.then(function (resp) {
        try {
          if (isGenStream && resp && typeof resp.clone === 'function') {
            const cloned = resp.clone();
            if (cloned.body && typeof cloned.body.getReader === 'function') {
              const reader = cloned.body.getReader();
              const utf8 = (typeof TextDecoder === 'function') ? new TextDecoder('utf-8') : null;
              const acc = createStreamAccumulator();
              let lastChunkEmit = 0;
              const pump = function () {
                reader.read().then(function (step) {
                  if (step && !step.done) {
                    if (utf8 && step.value) {
                      try {
                        acc.feedText(utf8.decode(step.value, { stream: true }), false);
                      } catch (e) { /* ignore decode error */ }
                    }
                    const now = Date.now();
                    if (now - lastChunkEmit >= 250) {
                      lastChunkEmit = now;
                      emit('net_chunk', { isGenStream: true });
                    }
                    pump();
                  } else {
                    if (utf8) {
                      try { acc.feedText(utf8.decode(), true); } catch (e) { /* ignore */ }
                    }
                    // A finished body is not a successful answer. 429/401 still carry a partial
                    // payload; reporting net_end made the turn runner treat that partial as done.
                    const failed = !!(resp && typeof resp.status === 'number' && resp.status >= 400);
                    markDone(failed ? 'net_error' : 'net_end', acc.summary());
                  }
                }).catch(function () {
                  markDone('net_error', acc.summary());
                });
              };
              pump();
              return resp;
            }
          }
        } catch (e) { /* fall back to immediate end */ }
        const failed = !!(resp && typeof resp.status === 'number' && resp.status >= 400);
        markDone(failed ? 'net_error' : 'net_end');
        return resp;
      }, function (err) {
        markDone('net_error');
        throw err;
      });
    };
  }

  // 2) Observe XMLHttpRequest (read-only listeners)
  if (typeof root.XMLHttpRequest === 'function' && root.XMLHttpRequest.prototype) {
    const XHRProto = root.XMLHttpRequest.prototype;
    const origOpen = XHRProto.open;
    const origSend = XHRProto.send;

    XHRProto.open = function (method, url) {
      try { this.__gwbUrl = String(url || ''); } catch (e) { this.__gwbUrl = ''; }
      return origOpen.apply(this, arguments);
    };

    XHRProto.send = function (body) {
      const url = this.__gwbUrl || '';
      if (!STREAM_URL_RE.test(url)) {
        return origSend.apply(this, arguments);
      }
      if (BATCH_URL_RE.test(url) || GEN_URL_RE.test(url)) {
        captureMetaFromRequest(url, body);
      }
      const isGenStream = GEN_URL_RE.test(url);
      if (isGenStream) activeStreams++;
      else activeRpcCount++;
      emit('net_start', { isGenStream: isGenStream, url: url.slice(0, 180) });

      const xhr = this;
      const acc = isGenStream ? createStreamAccumulator() : null;
      let lastOffset = 0;
      let settled = false;
      let lastProgEmit = 0;

      function feedXhrText(isFinal) {
        if (!acc) return;
        try {
          if (!xhr.responseType || xhr.responseType === 'text') {
            const txt = String(xhr.responseText || '');
            if (txt.length > lastOffset || isFinal) {
              const delta = txt.slice(lastOffset);
              lastOffset = txt.length;
              acc.feedText(delta, isFinal);
            }
          }
        } catch (e) { /* ignore */ }
      }

      function onProgress() {
        if (!isGenStream) return;
        feedXhrText(false);
        const now = Date.now();
        if (now - lastProgEmit >= 250) {
          lastProgEmit = now;
          emit('net_chunk', { isGenStream: true });
        }
      }
      function onLoadEnd() {
        feedXhrText(true);
        const failed = typeof xhr.status === 'number' && (xhr.status === 0 || xhr.status >= 400);
        finish(failed ? 'net_error' : 'net_end');
      }
      function onErr() {
        feedXhrText(true);
        finish('net_error');
      }
      function onTimeout() {
        finish('net_error');
      }
      function finish(evName) {
        if (settled) return;
        settled = true;
        try {
          xhr.removeEventListener('progress', onProgress);
          xhr.removeEventListener('loadend', onLoadEnd);
          xhr.removeEventListener('error', onErr);
          xhr.removeEventListener('abort', onErr);
          xhr.removeEventListener('timeout', onTimeout);
        } catch (e) { /* ignore */ }
        if (isGenStream) {
          activeStreams = Math.max(0, activeStreams - 1);
          lastStreamEndedAt = Date.now();
        } else {
          activeRpcCount = Math.max(0, activeRpcCount - 1);
        }
        emit(evName, Object.assign({ isGenStream: isGenStream, url: url.slice(0, 180) }, acc ? acc.summary() : {}));
      }

      try {
        xhr.addEventListener('progress', onProgress);
        xhr.addEventListener('loadend', onLoadEnd);
        xhr.addEventListener('error', onErr);
        xhr.addEventListener('abort', onErr);
        xhr.addEventListener('timeout', onTimeout);
      } catch (e) { /* ignore */ }

      try {
        return origSend.apply(this, arguments);
      } catch (err) {
        finish('net_error');
        throw err;
      }
    };
  }
})(typeof window !== 'undefined' ? window : globalThis);

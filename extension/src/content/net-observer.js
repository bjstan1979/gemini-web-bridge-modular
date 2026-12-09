/*
 * Read-only MAIN-world network observer for gemini.google.com.
 *
 * Observes Gemini's own streaming generation endpoints (StreamGenerate / BardChatUi)
 * without mutating requests or responses, and posts lightweight lifecycle signals
 * (`net_start`, `net_chunk`, `net_end`, `net_error`) to the isolated content script
 * so the Turn FSM knows with network-level certainty when a stream is active or done.
 */
(function (root) {
  'use strict';

  if (root.__GWB_NET_OBSERVER_INSTALLED__) return;
  root.__GWB_NET_OBSERVER_INSTALLED__ = true;

  const SOURCE_TAG = 'gwb-net-observer';
  const STREAM_URL_RE = /(?:StreamGenerate|BardChatUi\/data\/assistant\.lamda\.BardFrontendService\/StreamGenerate|\/_\/BardChatUi\/data\/batchexecute)/i;
  const GEN_URL_RE = /StreamGenerate/i;

  let activeStreams = 0;
  let activeRpcCount = 0;
  let lastStreamEndedAt = 0;

  function emit(event, extra) {
    try {
      const targetOrigin = (root.location && root.location.origin && root.location.origin !== 'null')
        ? root.location.origin
        : '*';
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

  function extractUrl(input) {
    if (!input) return '';
    if (typeof input === 'string') return input;
    if (typeof input.url === 'string') return input.url;
    try { return String(input); } catch (e) { return ''; }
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

      const isGenStream = GEN_URL_RE.test(url);
      if (isGenStream) {
        activeStreams++;
      } else {
        activeRpcCount++;
      }
      emit('net_start', { isGenStream: isGenStream, url: url.slice(0, 180) });

      let settled = false;
      const markDone = function (evName) {
        if (settled) return;
        settled = true;
        if (isGenStream) {
          activeStreams = Math.max(0, activeStreams - 1);
          lastStreamEndedAt = Date.now();
        } else {
          activeRpcCount = Math.max(0, activeRpcCount - 1);
        }
        emit(evName, { isGenStream: isGenStream, url: url.slice(0, 180) });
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
              let lastChunkEmit = 0;
              const pump = function () {
                reader.read().then(function (step) {
                  if (step && !step.done) {
                    const now = Date.now();
                    if (now - lastChunkEmit >= 250) {
                      lastChunkEmit = now;
                      emit('net_chunk', { isGenStream: true });
                    }
                    pump();
                  } else {
                    markDone('net_end');
                  }
                }).catch(function () {
                  markDone('net_error');
                });
              };
              pump();
              return resp;
            }
          }
        } catch (e) { /* fall back to immediate end */ }
        markDone('net_end');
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

    XHRProto.send = function () {
      const url = this.__gwbUrl || '';
      if (!STREAM_URL_RE.test(url)) {
        return origSend.apply(this, arguments);
      }
      const isGenStream = GEN_URL_RE.test(url);
      if (isGenStream) activeStreams++;
      else activeRpcCount++;
      emit('net_start', { isGenStream: isGenStream, url: url.slice(0, 180) });

      const xhr = this;
      let settled = false;
      let lastProgEmit = 0;
      function onProgress() {
        if (!isGenStream) return;
        const now = Date.now();
        if (now - lastProgEmit >= 250) {
          lastProgEmit = now;
          emit('net_chunk', { isGenStream: true });
        }
      }
      function onLoadEnd() { finish('net_end'); }
      function onErr() { finish('net_error'); }
      function finish(evName) {
        if (settled) return;
        settled = true;
        try {
          xhr.removeEventListener('progress', onProgress);
          xhr.removeEventListener('loadend', onLoadEnd);
          xhr.removeEventListener('error', onErr);
          xhr.removeEventListener('abort', onErr);
        } catch (e) { /* ignore */ }
        if (isGenStream) {
          activeStreams = Math.max(0, activeStreams - 1);
          lastStreamEndedAt = Date.now();
        } else {
          activeRpcCount = Math.max(0, activeRpcCount - 1);
        }
        emit(evName, { isGenStream: isGenStream, url: url.slice(0, 180) });
      }

      try {
        xhr.addEventListener('progress', onProgress);
        xhr.addEventListener('loadend', onLoadEnd);
        xhr.addEventListener('error', onErr);
        xhr.addEventListener('abort', onErr);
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

/*
 * Pure, stateless parser for Gemini Web's BardChatUi wire formats:
 *   1. StreamGenerate (streaming generation chunks -> raw Markdown + thinking trace)
 *   2. batchexecute:
 *        - MaZiqc: list recent conversations
 *        - hNvQHb: read full turn history of a conversation
 *
 * Loaded in MAIN world (before net-observer.js), MV3 Service Worker (before bridge-ws.js),
 * and directly testable in Node.js without a browser.
 */
(function (root) {
  'use strict';

  function stripXssiPrefix(text) {
    return String(text || '').replace(/^\)\]\}'\s*\r?\n?/, '');
  }

  function normalizeConvId(raw) {
    const s = String(raw || '').trim();
    if (!s) return '';
    return s.replace(/^c_/, '');
  }

  /**
   * Extract optional Google multi-account URL prefix (e.g. "/u/1") from a Gemini URL.
   */
  function extractAccountPrefix(urlStr) {
    const m = String(urlStr || '').match(/^https?:\/\/(?:[^/]+\.)?gemini\.google\.com(\/u\/\d+)(?:\/|[?#]|$)/i);
    return m ? m[1] : '';
  }

  const MAX_STREAM_BUFFER_CHARS = 8 * 1024 * 1024;

  /**
   * Parse complete JSON array frames from a Google length-prefixed / line-delimited
   * RPC response body (used by both StreamGenerate and batchexecute with rt=c).
   */
  function parseRpcFrames(rawText) {
    const cleaned = stripXssiPrefix(rawText);
    if (!cleaned) return [];
    const frames = [];
    const lines = cleaned.split(/\r?\n/);
    for (let i = 0; i < lines.length; i++) {
      const line = lines[i].trim();
      if (!line || line[0] !== '[') continue;
      try {
        const parsed = JSON.parse(line);
        if (Array.isArray(parsed)) frames.push(parsed);
      } catch (e) { /* incomplete or non-JSON line */ }
    }
    return frames;
  }

  /**
   * Incremental streaming frame decoder for ReadableStream / XHR progressive chunks.
   */
  function createStreamFrameDecoder() {
    let buffer = '';
    let strippedPrefix = false;

    function push(chunkText, isFinal) {
      if (chunkText) buffer += String(chunkText);
      if (!strippedPrefix && buffer.length >= 4) {
        buffer = stripXssiPrefix(buffer);
        strippedPrefix = true;
      }
      const frames = [];
      // Parse complete lines before enforcing the buffer ceiling: one large
      // network chunk may contain many small, valid WRB frames.
      let nlIdx;
      while ((nlIdx = buffer.indexOf('\n')) !== -1) {
        const line = buffer.slice(0, nlIdx).trim();
        buffer = buffer.slice(nlIdx + 1);
        if (!line || line[0] !== '[') continue;
        try {
          const parsed = JSON.parse(line);
          if (Array.isArray(parsed)) frames.push(parsed);
        } catch (e) { /* skip non-JSON line */ }
      }
      if (buffer.length > MAX_STREAM_BUFFER_CHARS) {
        // Guard against malformed/unbounded streams without newlines.
        const lastNl = buffer.lastIndexOf('\n');
        buffer = lastNl !== -1 ? buffer.slice(lastNl + 1) : buffer.slice(-MAX_STREAM_BUFFER_CHARS);
      }
      if (isFinal) {
        const tail = buffer.trim();
        buffer = '';
        if (tail && tail[0] === '[') {
          try {
            const parsed = JSON.parse(tail);
            if (Array.isArray(parsed)) frames.push(parsed);
          } catch (e) { /* ignore incomplete tail */ }
        }
      }
      return frames;
    }

    return { push: push };
  }

  /**
   * Unwrap `"wrb.fr"` envelopes from a parsed outer RPC frame.
   * Returns array of `{ rpcId, payload }`.
   */
  function extractWrbPayloads(frame) {
    const out = [];
    if (!Array.isArray(frame)) return out;
    const entries = (typeof frame[0] === 'string' && frame[0] === 'wrb.fr') ? [frame] : frame;
    for (let i = 0; i < entries.length; i++) {
      const entry = entries[i];
      if (!Array.isArray(entry) || entry[0] !== 'wrb.fr') continue;
      const rpcId = typeof entry[1] === 'string' ? entry[1] : '';
      const rawPayload = entry[2];
      if (typeof rawPayload === 'string' && rawPayload.trim()) {
        try {
          out.push({ rpcId: rpcId, payload: JSON.parse(rawPayload) });
        } catch (e) { /* ignore malformed inner JSON */ }
      } else if (Array.isArray(rawPayload)) {
        out.push({ rpcId: rpcId, payload: rawPayload });
      }
    }
    return out;
  }

  function extractThoughtFromCandidate(cand) {
    if (!Array.isArray(cand)) return '';
    // Primary location observed in Gemini Web thinking models: cand[37][0][0]
    const slot37 = cand[37];
    if (Array.isArray(slot37)) {
      if (Array.isArray(slot37[0]) && typeof slot37[0][0] === 'string') {
        return slot37[0][0];
      }
      if (typeof slot37[0] === 'string') {
        return slot37[0];
      }
    }
    return '';
  }

  /**
   * Extract cumulative Markdown text, thinking trace, and conversation ID
   * from a single unwrapped StreamGenerate payload.
   */
  function extractStreamTurnSnapshot(payload) {
    if (!Array.isArray(payload)) return null;
    let convId = '';
    let responseId = '';
    if (Array.isArray(payload[1])) {
      if (typeof payload[1][0] === 'string') convId = normalizeConvId(payload[1][0]);
      if (typeof payload[1][1] === 'string') responseId = String(payload[1][1]);
    }
    const candidates = payload[4];
    if (!Array.isArray(candidates) || !candidates.length) {
      return convId ? { conversationId: convId, responseId: responseId, text: '', thought: '' } : null;
    }
    const cand = candidates[0];
    if (!Array.isArray(cand)) return null;

    let text = '';
    if (Array.isArray(cand[1])) {
      const parts = cand[1].filter(function (x) { return typeof x === 'string'; });
      if (parts.length) text = parts.join('\n');
    } else if (typeof cand[1] === 'string') {
      text = cand[1];
    }

    const thought = extractThoughtFromCandidate(cand);
    if (!text && !thought && !convId) return null;
    return {
      conversationId: convId,
      responseId: responseId,
      text: text,
      thought: thought
    };
  }

  /**
   * Parse `batchexecute` MaZiqc response into normalized conversation list items.
   */
  function parseBatchConversationsList(rawText, activeConvId, accountPrefix) {
    const frames = parseRpcFrames(rawText);
    const activeNorm = normalizeConvId(activeConvId);
    const prefix = /^\/u\/\d+$/.test(String(accountPrefix || '')) ? String(accountPrefix) : '';
    const items = [];
    const seen = new Set();

    for (let f = 0; f < frames.length; f++) {
      const wrbs = extractWrbPayloads(frames[f]);
      for (let w = 0; w < wrbs.length; w++) {
        const payload = wrbs[w].payload;
        if (!Array.isArray(payload)) continue;
        // MaZiqc typically returns conversation rows at payload[2] (or payload[0] in some variants)
        const rawCands = [payload[2], payload[0]];
        for (let k = 0; k < payload.length; k++) {
          if (k !== 2 && k !== 0 && Array.isArray(payload[k])) rawCands.push(payload[k]);
        }
        const candidates = rawCands.filter(Array.isArray);
        for (let c = 0; c < candidates.length; c++) {
          const list = candidates[c];
          for (let i = 0; i < list.length; i++) {
            const row = list[i];
            if (!Array.isArray(row) || row.length < 2) continue;
            const rawId = typeof row[0] === 'string' ? row[0].trim() : '';
            const rawTitle = typeof row[1] === 'string' ? row[1].trim() : '';
            if (!rawId || !/^c_[a-zA-Z0-9_-]{6,}$/.test(rawId)) continue;
            const id = normalizeConvId(rawId);
            if (!id || seen.has(id)) continue;
            seen.add(id);
            const title = (rawTitle || ('Chat ' + id.slice(0, 8))).replace(/\s+/g, ' ').slice(0, 80);
            items.push({
              id: id,
              title: title,
              url: 'https://gemini.google.com' + prefix + '/app/' + id,
              active: !!(activeNorm && activeNorm === id)
            });
            if (items.length >= 25) return items;
          }
        }
      }
    }
    return items;
  }

  /**
   * Parse `batchexecute` hNvQHb response into exact, untruncated conversation turns.
   */
  function parseBatchConversationTurns(rawText, convId, accountPrefix) {
    const frames = parseRpcFrames(rawText);
    const normId = normalizeConvId(convId);
    const prefix = /^\/u\/\d+$/.test(String(accountPrefix || '')) ? String(accountPrefix) : '';
    const rawTurns = [];

    for (let f = 0; f < frames.length; f++) {
      const wrbs = extractWrbPayloads(frames[f]);
      for (let w = 0; w < wrbs.length; w++) {
        const payload = wrbs[w].payload;
        if (!Array.isArray(payload) || !Array.isArray(payload[0])) continue;
        const turnList = payload[0];
        for (let i = 0; i < turnList.length; i++) {
          const entry = turnList[i];
          if (!Array.isArray(entry)) continue;

          // Extract user prompt (entry[2][0] is typically array of prompt strings)
          let userPrompt = '';
          if (Array.isArray(entry[2])) {
            if (Array.isArray(entry[2][0])) {
              userPrompt = entry[2][0].filter(function (x) { return typeof x === 'string'; }).join('\n');
            } else if (typeof entry[2][0] === 'string') {
              userPrompt = entry[2][0];
            }
          }

          // Extract assistant answer (entry[3][0][0][1][0] is primary candidate markdown)
          let assistantReply = '';
          let thought = '';
          if (Array.isArray(entry[3]) && Array.isArray(entry[3][0]) && entry[3][0].length) {
            const cand = entry[3][0][0];
            if (Array.isArray(cand)) {
              if (Array.isArray(cand[1])) {
                assistantReply = cand[1].filter(function (x) { return typeof x === 'string'; }).join('\n');
              } else if (typeof cand[1] === 'string') {
                assistantReply = cand[1];
              }
              thought = extractThoughtFromCandidate(cand);
            }
          }

          // Optional timestamp (epoch seconds) at entry[4][0] if present
          let ts = 0;
          if (Array.isArray(entry[4]) && typeof entry[4][0] === 'number') {
            ts = entry[4][0];
          }

          if (userPrompt || assistantReply) {
            rawTurns.push({
              userPrompt: String(userPrompt || '').replace(/\r\n?/g, '\n').trim(),
              assistantReply: String(assistantReply || '').replace(/\r\n?/g, '\n').trim(),
              thought: String(thought || '').trim(),
              ts: ts
            });
          }
        }
      }
    }

    if (!rawTurns.length) {
      return null;
    }

    // hNvQHb typically returns turns newest-first; if timestamps exist and are descending,
    // reverse to chronological order (oldest -> newest). If no timestamps, hNvQHb default is newest-first.
    let turns = rawTurns.slice();
    if (turns.length >= 2) {
      const firstTs = turns[0].ts;
      const lastTs = turns[turns.length - 1].ts;
      if (firstTs && lastTs) {
        if (firstTs > lastTs) turns.reverse();
      } else {
        // Default Gemini hNvQHb ordering is newest-first
        turns.reverse();
      }
    }

    const lastTurn = turns[turns.length - 1];
    const lastReply = lastTurn.assistantReply || '';
    const lastPrompt = lastTurn.userPrompt || '';
    const thoughtFirstLine = lastTurn.thought ? lastTurn.thought.split('\n')[0].trim().slice(0, 140) : '';

    return {
      ok: true,
      conversationId: normId,
      url: normId ? ('https://gemini.google.com' + prefix + '/app/' + normId) : '',
      turns: turns,
      userTurnCount: turns.filter(function (t) { return !!t.userPrompt; }).length,
      responseCount: turns.filter(function (t) { return !!t.assistantReply; }).length,
      lastUserPrompt: lastPrompt,
      lastReply: lastReply,
      lastReplyChars: lastReply.length,
      thoughtHeader: thoughtFirstLine,
      phase: lastReply ? 'completed' : 'empty'
    };
  }

  /**
   * Extract SNlM0e (at), cfb2h (bl), and FdrFJe (f.sid) from Gemini HTML page source.
   */
  function extractSessionMetaFromHtml(html) {
    const s = String(html || '');
    const pick = function (key) {
      const m = s.match(new RegExp('"' + key + '"\\s*:\\s*"([^"]+)"'));
      return m ? m[1] : '';
    };
    const at = pick('SNlM0e');
    const bl = pick('cfb2h');
    const fSid = pick('FdrFJe');
    if (!at) return null;
    return { at: at, bl: bl, fSid: fSid };
  }

  const api = Object.freeze({
    stripXssiPrefix: stripXssiPrefix,
    normalizeConvId: normalizeConvId,
    extractAccountPrefix: extractAccountPrefix,
    parseRpcFrames: parseRpcFrames,
    createStreamFrameDecoder: createStreamFrameDecoder,
    extractWrbPayloads: extractWrbPayloads,
    extractStreamTurnSnapshot: extractStreamTurnSnapshot,
    parseBatchConversationsList: parseBatchConversationsList,
    parseBatchConversationTurns: parseBatchConversationTurns,
    extractSessionMetaFromHtml: extractSessionMetaFromHtml
  });

  root.GWB_RPC_PARSER = api;
  if (typeof module !== 'undefined' && module.exports) {
    module.exports = api;
  }
})(typeof globalThis !== 'undefined' ? globalThis : (typeof self !== 'undefined' ? self : window));

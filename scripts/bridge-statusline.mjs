#!/usr/bin/env node
/**
 * Custom session-only statusLine script for agy CLI in Gemini Web Bridge mode.
 * Configured strictly via <project-root>/agy-session-settings.json (--settings),
 * so normal agy CLI and its usage-monitor plugin remain 100% untouched.
 *
 * Queries http://127.0.0.1:18765/api/state directly (no proxy, <15ms) and prints
 * a single ANSI status line showing:
 *   - Bridge / Extension WS connection badge
 *   - Official Gemini Web remaining quota (Current & Weekly %)
 *   - Live Gemini Web session context meter (turns & % of hard limit)
 *   - Active Gemini Web model, Thinking Level, and Chat/Task mode
 */

import fs from 'node:fs';
import http from 'node:http';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const SCRIPT_DIR = path.dirname(fileURLToPath(import.meta.url));
const PROJECT_ROOT = path.resolve(SCRIPT_DIR, '..');

function loadBridgeConnection() {
  let host = '127.0.0.1';
  let port = 18765;
  let token = process.env.GWB_TOKEN || '';
  try {
    const cfg = JSON.parse(fs.readFileSync(path.join(PROJECT_ROOT, 'config.json'), 'utf8').replace(/^\uFEFF/, ''));
    if (cfg && cfg.host) host = String(cfg.host);
    if (cfg && cfg.port) port = Number(cfg.port) || port;
  } catch {}
  if (!token) {
    try {
      const sec = JSON.parse(fs.readFileSync(path.join(PROJECT_ROOT, 'secrets.json'), 'utf8').replace(/^\uFEFF/, ''));
      if (sec && sec.bridge_token) token = String(sec.bridge_token);
    } catch {}
  }
  return { host, port, token };
}

const { host: HOST, port: PORT, token: TOKEN } = loadBridgeConnection();

const RESET = '\x1b[0m';
const DIM = '\x1b[90m';
const BOLD = '\x1b[1m';
const GREEN = '\x1b[38;2;34;197;94m';
const YELLOW = '\x1b[38;2;234;179;8m';
const RED = '\x1b[38;2;239;68;68m';
const BLUE = '\x1b[38;2;96;165;250m';
const PURPLE = '\x1b[38;2;192;132;252m';
const WHITE = '\x1b[38;2;226;232;240m';

function drainStdin(timeoutMs = 80) {
  if (process.stdin.isTTY) return Promise.resolve();
  return new Promise((resolve) => {
    let done = false;
    const finish = () => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      try { process.stdin.pause(); } catch {}
      resolve();
    };
    const timer = setTimeout(finish, timeoutMs);
    process.stdin.on('data', () => {});
    process.stdin.on('end', finish);
    process.stdin.on('error', finish);
    process.stdin.resume();
  });
}

function fetchBridgeState(timeoutMs = 350) {
  return new Promise((resolve) => {
    const headers = TOKEN ? { 'x-goog-api-key': TOKEN } : {};
    const req = http.get(
      { host: HOST, port: PORT, path: '/api/state', headers, timeout: timeoutMs },
      (res) => {
        if (res.statusCode !== 200) {
          res.resume();
          resolve(null);
          return;
        }
        let body = '';
        res.setEncoding('utf8');
        res.on('data', (chunk) => { body += chunk; });
        res.on('end', () => {
          try {
            resolve(JSON.parse(body));
          } catch {
            resolve(null);
          }
        });
      }
    );
    req.on('timeout', () => { req.destroy(); resolve(null); });
    req.on('error', () => resolve(null));
  });
}

function quotaColor(remainPct) {
  if (remainPct <= 15) return RED;
  if (remainPct <= 40) return YELLOW;
  return GREEN;
}

function contextColor(level, pct) {
  if (level === 'hard' || pct >= 85) return RED;
  if (level === 'soft' || pct >= 50) return YELLOW;
  return BLUE;
}

async function main() {
  const [, st] = await Promise.all([drainStdin(), fetchBridgeState()]);

  if (!st || !st.ok) {
    process.stdout.write(`${RED}● 网页桥离线${RESET} ${DIM}(127.0.0.1:${PORT})${RESET}`);
    return;
  }

  const ext = st.extension || {};
  const connected = !!st.extension_connected;
  const sess = st.session || {};
  const usage = st.usage || {};
  const off = usage.official || {};

  const parts = [];

  // 1. Connection + Busy status
  if (!connected) {
    parts.push(`${RED}● 扩展未连${RESET}`);
  } else if (sess.busy) {
    parts.push(`${YELLOW}● 生成中${RESET}`);
  } else {
    parts.push(`${GREEN}● 网页桥${RESET}`);
  }

  // 2. Official Gemini Web Remaining Quota
  if (typeof off.currentPct === 'number') {
    const curRem = Math.max(0, 100 - off.currentPct);
    const cCol = quotaColor(curRem);
    let qStr = `${cCol}网页余 ${BOLD}${curRem}%${RESET}`;
    if (typeof off.weeklyPct === 'number') {
      const wkRem = Math.max(0, 100 - off.weeklyPct);
      const wCol = quotaColor(wkRem);
      qStr += ` ${DIM}·${RESET} ${wCol}周余 ${wkRem}%${RESET}`;
    }
    parts.push(qStr);
  } else {
    parts.push(`${DIM}网页余 待同步(!usage)${RESET}`);
  }

  // 3. Gemini Web Session Context Meter
  const turns = Number(sess.turn_count || 0);
  const estTok = Number(sess.est_total_tokens || 0);
  const hardTok = Number(sess.hard_warn_tokens || 250000);
  const ctxPct = Math.min(100, Math.round((estTok / Math.max(1, hardTok)) * 100));
  const ctxCol = contextColor(sess.guard_level, ctxPct);
  parts.push(`${ctxCol}上下文 ${turns}轮/${ctxPct}%${RESET}`);

  // 4. Active Gemini Web Model + Thinking Level + Chat/Task Mode
  const model = ext.active_model || 'Web';
  const think = ext.thinking_level ? `·${ext.thinking_level}` : '';
  const mode = ext.chat_mode || 'Chat';
  parts.push(`${PURPLE}${model}${think}${RESET} ${DIM}·${RESET} ${WHITE}${mode}${RESET}`);

  process.stdout.write(parts.join(` ${DIM}|${RESET} `));
}

main().catch(() => {});

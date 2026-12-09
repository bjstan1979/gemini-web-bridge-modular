/*
 * EXAMPLE — copy/adapt as needed. The real file `bridge-bootstrap.js` is generated
 * locally by `bridge/wsl_launcher.py` (or `python -m bridge.wsl_proc sync-extension`)
 * and is intentionally NOT committed, because it embeds this machine's bridge token.
 *
 * If `bridge-bootstrap.js` is absent, the extension still loads: the WebSocket client
 * falls back to chrome.storage settings and then to the defaults below, which leaves it
 * disconnected until a real bootstrap is generated. That is the expected state for a
 * fresh clone.
 */
(function (root) {
  'use strict';
  root.GEMINI_BRIDGE_BOOTSTRAP = {
    wsUrl: 'ws://127.0.0.1:18765/ws/extension',
    httpUrl: 'http://127.0.0.1:18765',
    token: '',
    profileId: 'default'
  };
})(typeof globalThis !== 'undefined' ? globalThis : self);

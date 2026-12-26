'use strict';

// Isolated-world relay for page-hook.js. DOM events cross worlds
// synchronously, so the report leaves the renderer before a native dialog
// blocks the page.
(() => {
  // After an extension reload the old relay object stays in this world but
  // its chrome.runtime is gone, so a fresh injection must register again.
  if (globalThis.__opticsChromeBridgeRelay?.alive()) return;
  globalThis.__opticsChromeBridgeRelay = { alive: () => Boolean(chrome.runtime?.id) };

  document.addEventListener('__optics_chrome_bridge_event', (event) => {
    if (!chrome.runtime?.id) return;
    let payload;
    try {
      payload = JSON.parse(event.detail);
    } catch {
      return;
    }
    chrome.runtime.sendMessage({
      type: 'opticsBridge.pageEvent',
      kind: payload?.kind,
      entry: payload?.entry,
    }).catch(() => {});
  }, true);
})();

'use strict';

// Runs in the page (MAIN) world at document_start. It reports every
// alert/confirm/prompt to the bridge so Optics notices them without a
// debugger session, and answers them without blocking while an Optics action
// or a Handle Dialogs policy is active. Outside those the native dialog shows
// as usual. Console capture starts only once Optics owns the tab.
(() => {
  const REPORT_EVENT = '__optics_chrome_bridge_event';
  const CONTROL_EVENT = '__optics_chrome_bridge_control';
  const PING_EVENT = '__optics_chrome_bridge_ping';
  const MAX_MESSAGE_CHARS = 4000;
  const MAX_ARG_CHARS = 1000;
  const MAX_KEYS = 20;

  // Tabs open before the extension loaded get this file injected again; ask
  // an earlier copy through a cancelable event instead of a window property.
  if (!document.dispatchEvent(new CustomEvent(PING_EVENT, { cancelable: true }))) return;
  document.addEventListener(PING_EVENT, (event) => event.preventDefault(), true);

  const native = {
    alert: window.alert,
    confirm: window.confirm,
    prompt: window.prompt,
  };
  let control = { until: 0, policy: null, capture: false };

  document.addEventListener(CONTROL_EVENT, (event) => {
    try {
      const detail = JSON.parse(event.detail);
      control = {
        until: Date.now() + Math.max(0, Math.min(120000, Number(detail.windowMs) || 0)),
        policy: detail.policy && typeof detail.policy === 'object' ? detail.policy : null,
        capture: detail.capture === true,
      };
      if (control.capture) installConsoleCapture();
    } catch {
      // Ignore malformed control messages.
    }
  }, true);

  function report(kind, entry) {
    try {
      document.dispatchEvent(new CustomEvent(REPORT_EVENT, {
        detail: JSON.stringify({ kind, entry }),
      }));
    } catch {
      // Reporting must never break the page.
    }
  }

  function maskAsNative(fn, name) {
    Object.defineProperty(fn, 'name', { value: name });
    Object.defineProperty(fn, 'toString', { value: () => `function ${name}() { [native code] }` });
    return fn;
  }

  function answer(type, policy, defaultPrompt) {
    if (type === 'alert') return { accepted: true, value: undefined };
    const accepted = policy ? policy.accept !== false : false;
    if (type === 'confirm') return { accepted, value: accepted };
    if (!accepted) return { accepted, value: null };
    const text = typeof policy.promptText === 'string' ? policy.promptText : defaultPrompt;
    return { accepted, value: text };
  }

  function nativeOutcome(type, value) {
    if (type === 'alert') return true;
    return type === 'confirm' ? value === true : value !== null;
  }

  function wrapDialog(type) {
    const original = native[type];
    if (typeof original !== 'function') return;
    window[type] = maskAsNative(function (message, defaultPrompt) {
      const info = {
        type,
        message: String(message === undefined ? '' : message).slice(0, 2000),
        at: Date.now(),
      };
      if (control.policy || control.until > Date.now()) {
        const result = answer(type, control.policy, String(defaultPrompt ?? ''));
        report('dialog', { ...info, phase: 'auto', accepted: result.accepted });
        return result.value;
      }
      report('dialog', { ...info, phase: 'opening' });
      let value;
      try {
        value = original.apply(this, arguments);
      } finally {
        report('dialog', { ...info, phase: 'closed', accepted: nativeOutcome(type, value) });
      }
      return value;
    }, type);
  }

  wrapDialog('alert');
  wrapDialog('confirm');
  wrapDialog('prompt');

  // Chrome's popup blocker drops window.open without a user gesture (for
  // example after a synthetic element.click()) and only shows an omnibox icon.
  const nativeOpen = window.open;
  if (typeof nativeOpen === 'function') {
    window.open = maskAsNative(function (url) {
      // With noopener the call returns null for a popup that opened too; Chrome blocks one only without a user gesture.
      const quiet = navigator.userActivation?.isActive && /\bno(opener|referrer)\b/i.test(String(arguments[2] ?? ''));
      const opened = nativeOpen.apply(this, arguments);
      if (!opened && !quiet) {
        let resolved = String(url === undefined ? '' : url);
        try {
          resolved = new URL(resolved, location.href).href;
        } catch {
          // Keep the raw value.
        }
        report('dialog', { type: 'popup', phase: 'blocked', url: resolved, at: Date.now() });
      }
      return opened;
    }, 'open');
  }

  function preview(value, depth) {
    if (typeof value === 'string') return value.slice(0, MAX_ARG_CHARS);
    if (value instanceof Error) return value.stack || `${value.name}: ${value.message}`;
    if (typeof value === 'function') return `function ${value.name}`;
    if (value === null || typeof value !== 'object') return String(value);
    return previewObject(value, depth);
  }

  function previewObject(value, depth) {
    if (depth > 1) return Array.isArray(value) ? '[…]' : '{…}';
    const keys = Object.keys(value);
    const parts = keys.slice(0, MAX_KEYS).map((key) => {
      // Reading an accessor would run the page's getter.
      const own = Object.getOwnPropertyDescriptor(value, key);
      const inner = own && 'value' in own ? preview(own.value, depth + 1) : '(getter)';
      return Array.isArray(value) ? inner : `${key}: ${inner}`;
    });
    if (keys.length > MAX_KEYS) parts.push('…');
    return Array.isArray(value) ? `[${parts.join(', ')}]` : `{${parts.join(', ')}}`;
  }

  function formatArg(arg) {
    try {
      return preview(arg, 0).slice(0, MAX_ARG_CHARS);
    } catch {
      return '[unserializable]';
    }
  }

  function reportLog(source, level, message) {
    if (!control.capture) return;
    report('log', { source, level, message: message.slice(0, MAX_MESSAGE_CHARS), ts: Date.now() / 1000 });
  }

  const LEVELS = { error: 'error', warn: 'warning', info: 'info', log: 'info', debug: 'debug' };
  let consoleCaptured = false;

  function wrapConsole(method, level) {
    const original = console[method];
    if (typeof original !== 'function') return;
    console[method] = maskAsNative(function (...args) {
      if (control.capture) reportLog('console', level, args.map(formatArg).join(' '));
      return original.apply(this, args);
    }, method);
  }

  function installConsoleCapture() {
    if (consoleCaptured) return;
    consoleCaptured = true;
    for (const [method, level] of Object.entries(LEVELS)) wrapConsole(method, level);
    window.addEventListener('error', (event) => {
      reportLog('pageerror', 'error', String(event.error?.stack || event.message || 'Uncaught error'));
    });
    window.addEventListener('unhandledrejection', (event) => {
      const reason = event.reason;
      reportLog('pageerror', 'error', reason instanceof Error ? reason.stack || reason.message : `Unhandled rejection: ${formatArg(reason)}`);
    });
  }
})();

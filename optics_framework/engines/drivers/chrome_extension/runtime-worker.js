'use strict';

const HOST = 'org.optics_framework.chrome_bridge';
const POPUP_DOM_FILE = 'popup-dom.js';
const VISIBLE_RECTS_FILE = 'visible-rects.js';
const CONTENT_SCRIPT_FILE = 'content-bridge.js';
const PAGE_HOOK_FILE = 'page-hook.js';
const DIALOG_RELAY_FILE = 'dialog-relay.js';
const OFFSCREEN_FILE = 'offscreen.html';
const CONTROL_EVENT = '__optics_chrome_bridge_control';
const BRIDGE_VERSION = chrome.runtime.getManifest().version;
const DEBUGGER_PROTOCOL_VERSION = '1.3';
const DIALOG_ACTION_GRACE_MS = 150;
const DIALOG_PROBE_MS = 300;
const AGENT_WINDOW_MS = 10000;
const DEBUGGER_IDLE_MS = 15000;
const INFOBAR_SETTLE_MS = 350;
const FILE_CHOOSER_WAIT_MS = 5000;
const PAGE_ENABLE_TIMEOUT_MS = 1500;
const CDP_SCREENSHOT_TIMEOUT_MS = 10000;
const CAPTURE_SPACING_MS = 500;
const DEFAULT_TIMEOUT_MS = 30000;
const MAX_TIMEOUT_MS = 330000;
const REPLY_MARGIN_MS = 250;
const REPLY_MARGIN_MAX_MS = 1000;
const ACTION_LOAD_CAP_MS = 10000;
const MAX_LOGS_PER_TAB = 500;
const MAX_NOTICES = 30;
// The fetch and XHR events an armed tab keeps between two reads of a wait; past it the oldest goes.
const MAX_NETWORK_EVENTS = 2000;
const MAX_NETWORK_BODY_BYTES = 1000000;
// Keep replies below the native protocol's 64 MiB limit with room for JSON framing and escaping.
const MAX_NETWORK_TAKE_BYTES = 32 * 1024 * 1024;
const NETWORK_TYPES = new Set(['Fetch', 'XHR']);
const NETWORK_EVENTS = new Set([
  'Network.requestWillBeSent',
  'Network.responseReceived',
  'Network.dataReceived',
  'Network.loadingFinished',
  'Network.loadingFailed',
]);
// What a run may keep in force on a tab. Chrome drops each one when the tab's debugger session ends.
const HELD_METHODS = new Set([
  'Network.enable',
  'Network.emulateNetworkConditions',
  'Emulation.setDeviceMetricsOverride',
  'Emulation.clearDeviceMetricsOverride',
  'Emulation.setEmulatedMedia',
  'Fetch.enable',
  'Fetch.disable',
  'WebAuthn.enable',
  'WebAuthn.addVirtualAuthenticator',
]);
const MAX_CLOSED_TABS = 50;
// The press keywords take a repeat of up to 100.
const MAX_REPEAT = 100;
const RECONNECT_BASE_MS = 500;
const RECONNECT_MAX_MS = 30000;
const BUSY_LINGER_MS = 1000;

class BridgeError extends Error {
  constructor(code, message, data = {}) {
    super(message);
    this.code = code;
    this.data = data;
  }
}

function fail(code, message, data) {
  throw new BridgeError(code, message, data);
}

const CHROME_ERROR_CODES = [
  [/No tab with id/i, 'no_tab'],
  [/Cannot access|cannot be scripted|Missing host permission|chrome:\/\//i, 'not_scriptable'],
  [/No frame with id|Frame with ID \d+ (?:was removed|is showing error page)/i, 'element_gone'],
];

// chrome.debugger rejects with the CDP error object as JSON text.
function chromeErrorText(error) {
  const text = String(error?.message || error);
  try {
    return String(JSON.parse(text).message || text);
  } catch {
    return text;
  }
}

function toWireError(error) {
  if (error instanceof BridgeError) return { ...error.data, code: error.code, message: error.message };
  const message = chromeErrorText(error);
  const match = CHROME_ERROR_CODES.find(([pattern]) => pattern.test(message));
  return { code: match ? match[1] : 'internal', message };
}

function delay(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function withTimeout(promise, ms, message) {
  let timer;
  const expiry = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new BridgeError('timeout', message)), ms);
  });
  return Promise.race([promise, expiry]).finally(() => clearTimeout(timer));
}

async function waitAtMost(promise, ms) {
  let timer;
  await Promise.race([promise, new Promise((resolve) => { timer = setTimeout(resolve, ms); })]);
  clearTimeout(timer);
}

function clampNumber(value, fallback, min, max) {
  const number = Number(value ?? fallback);
  return Math.max(min, Math.min(max, Number.isFinite(number) ? number : fallback));
}

function requireNumber(params, name) {
  const value = Number(params[name]);
  if (params[name] === undefined || params[name] === null || !Number.isFinite(value)) {
    fail('bad_params', `${name} must be a number`);
  }
  return value;
}

// A wait ends this long before the caller's limit, so the reply still fits: a slow machine needs more than the
// floor, and a long limit can spare it.
function remainingMs(params) {
  const margin = Math.min(REPLY_MARGIN_MAX_MS, Math.max(REPLY_MARGIN_MS, params.timeoutMs / 10));
  return Math.max(0, params.deadline - Date.now() - margin);
}

let port = null;
let reconnectTimer = null;
let reconnectAttempt = 0;
let identityReady = null;
let instanceId = null;
let profileLabel = '';
let controlEnabled = true;
let controlEpoch = 0;
let brokerMeta = { connected: false, browserName: 'Chromium', isDefault: false };

const debuggerSessions = new Map();
const tabStates = new Map();
const popupsSeen = new Set();
const closedTabs = new Map();

function randomId() {
  const bytes = new Uint8Array(12);
  crypto.getRandomValues(bytes);
  return [...bytes].map((b) => b.toString(16).padStart(2, '0')).join('');
}

async function ensureIdentity() {
  if (identityReady) return identityReady;
  identityReady = (async () => {
    const stored = await chrome.storage.local.get(['opticsInstanceId', 'opticsProfileLabel', 'opticsControlEnabled']);
    instanceId = stored.opticsInstanceId || randomId();
    profileLabel = typeof stored.opticsProfileLabel === 'string' ? stored.opticsProfileLabel : '';
    controlEnabled = stored.opticsControlEnabled !== false;
    if (!stored.opticsInstanceId) {
      await chrome.storage.local.set({ opticsInstanceId: instanceId });
    }
    return { instanceId, label: profileLabel, controlEnabled };
  })();
  return identityReady;
}

const KNOWN_BRANDS = [['Microsoft Edge', 'msedge'], ['Brave', 'brave'], ['Google Chrome', 'chrome']];
const GENERIC_BRANDS = new Set(['Chromium']);

// UA client hints name the product but not the channel, so Chrome Beta/Dev
// report "chrome"; the native host can refine that from its parent process.
function browserBrand() {
  const names = (navigator.userAgentData?.brands || []).map((entry) => entry.brand);
  if (navigator.brave) return { brand: 'brave', brandName: 'Brave' };
  const known = KNOWN_BRANDS.find(([name]) => names.includes(name));
  if (known) return { brand: known[1], brandName: known[0] };
  const other = names.find((name) => !GENERIC_BRANDS.has(name) && !/not.?a.?brand/i.test(name));
  return { brand: 'chromium', brandName: other || 'Chromium' };
}

async function profileEmail() {
  try {
    const info = await chrome.identity.getProfileUserInfo({ accountStatus: 'ANY' });
    return info?.email || '';
  } catch {
    return '';
  }
}

async function helloMessage() {
  const id = await ensureIdentity();
  const [tabs, email] = await Promise.all([chrome.tabs.query({}).catch(() => []), profileEmail()]);
  return {
    type: 'hello',
    role: 'extension-host',
    instanceId: id.instanceId,
    label: profileLabel,
    extensionId: chrome.runtime.id,
    ...browserBrand(),
    version: BRIDGE_VERSION,
    tabsCount: tabs.length,
    profileEmail: email,
    controlEnabled,
  };
}

async function postHello() {
  const hello = await helloMessage();
  try {
    port?.postMessage(hello);
  } catch {
    // Port disconnected before hello flushed.
  }
}

const BADGES = {
  off: { text: '', color: '#6b7280', title: 'Optics Chrome Bridge: not connected' },
  paused: { text: 'OFF', color: '#6b7280', title: 'Optics Chrome Bridge: control paused for this profile' },
  connected: { text: 'ON', color: '#0f766e', title: 'Optics Chrome Bridge: connected to Optics' },
  busy: { text: 'RUN', color: '#c2410c', title: 'Optics is controlling this browser' },
};
let badgeName = null;
let busyCount = 0;
let busyUntil = 0;

function desiredBadgeName() {
  if (!brokerMeta.connected) return 'off';
  if (!controlEnabled) return 'paused';
  return busyCount > 0 || Date.now() < busyUntil ? 'busy' : 'connected';
}

function refreshBadge() {
  const name = desiredBadgeName();
  if (name === badgeName) return;
  badgeName = name;
  const badge = BADGES[name];
  chrome.action.setBadgeText({ text: badge.text }).catch(() => {});
  chrome.action.setBadgeBackgroundColor({ color: badge.color }).catch(() => {});
  chrome.action.setTitle({ title: badge.title }).catch(() => {});
}

function handleBrokerControl(message) {
  if (message.type === 'broker.ack') {
    reconnectAttempt = 0;
    brokerMeta = {
      connected: true,
      browserName: message.browserName || brokerMeta.browserName,
      isDefault: Boolean(message.isDefault),
    };
    refreshBadge();
    return true;
  }
  if (message.type === 'broker.defaultChanged') {
    brokerMeta.isDefault = message.defaultInstanceId === instanceId;
    return true;
  }
  return message.type === 'response';
}

async function runRpc(message) {
  busyCount += 1;
  refreshBadge();
  try {
    return { result: await dispatch(message) };
  } catch (error) {
    return { error: toWireError(error) };
  } finally {
    busyCount -= 1;
    busyUntil = Date.now() + BUSY_LINGER_MS;
    setTimeout(refreshBadge, BUSY_LINGER_MS);
  }
}

async function handlePortMessage(message) {
  if (!message || typeof message !== 'object' || handleBrokerControl(message)) return;
  const reply = await runRpc(message);
  try {
    port?.postMessage({ id: message.id, ...reply });
  } catch {
    // The host went away while the request ran; the client times out.
  }
}

function handlePortDisconnect() {
  // Reading runtime.lastError is required: Chrome records an "Unchecked
  // runtime.lastError: Native host has exited" extension error if a native
  // messaging port disconnects and the callback never inspects the error.
  const lastError = chrome.runtime.lastError;
  if (lastError?.message) {
    console.warn(`Optics native host disconnected: ${lastError.message}`);
  }
  port = null;
  brokerMeta.connected = false;
  refreshBadge();
  scheduleReconnect();
}

function connectNative() {
  if (port) return;
  try {
    port = chrome.runtime.connectNative(HOST);
  } catch {
    scheduleReconnect();
    return;
  }
  port.onMessage.addListener(handlePortMessage);
  port.onDisconnect.addListener(handlePortDisconnect);
  void postHello();
}

// connectNative almost never throws: a missing or crashing host disconnects
// asynchronously, so only broker.ack proves the link and resets the backoff.
function scheduleReconnect() {
  if (reconnectTimer) return;
  const delayMs = Math.min(RECONNECT_MAX_MS, RECONNECT_BASE_MS * 2 ** Math.min(reconnectAttempt, 16));
  reconnectAttempt += 1;
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    connectNative();
  }, delayMs);
}

function connectNow() {
  clearTimeout(reconnectTimer);
  reconnectTimer = null;
  reconnectAttempt = 0;
  connectNative();
}

const RPC_HANDLERS = {
  'bridge.info': (p) => bridgeInfo(p),
  'bridge.reload': () => bridgeReload(),
  'tabs.list': () => tabsList(),
  'tabs.active': (p) => activeTab(p),
  'tabs.select': (p) => tabSelect(p),
  'tabs.create': (p) => tabCreate(p),
  'tabs.close': (p) => tabClose(p),
  'tabs.back': (p) => tabBack(p),
  'tabs.own': (p) => tabOwn(p, true),
  'tabs.disown': (p) => tabOwn(p, false),
  'page.navigate': (p) => pageNavigate(p),
  'page.locate': (p) => pageLocate(p),
  'page.source': (p) => pageSource(p),
  'page.interactive': (p) => pageInteractive(p),
  'page.click': (p) => pageClick(p),
  'page.actionPoint': (p) => pageActionPoint(p),
  'page.type': (p) => pageType(p),
  'page.clear': (p) => pageClear(p),
  'page.selectOption': (p) => pageSelectOption(p),
  'page.getText': (p) => pageGetText(p),
  'page.elementState': (p) => pageElementState(p),
  'page.scroll': (p) => pageScroll(p),
  'page.popupDom': (p) => pagePopupDom(p),
  'page.executeScript': (p) => pageExecuteScript(p),
  'page.screenshot': (p) => pageScreenshot(p),
  'page.waitUntilIdle': (p) => pageWaitUntilIdle(p),
  'page.logs': (p) => pageLogs(p),
  'page.clipboard': (p) => pageClipboard(p),
  'dialog.arm': (p) => dialogArm(p),
  'dialog.disarm': (p) => dialogDisarm(p),
  'dialog.get': (p) => dialogGet(p),
  'cdp.health': () => cdpHealth(),
  'cdp.click': (p) => cdpClick(p),
  'cdp.longPress': (p) => cdpLongPress(p),
  'cdp.drag': (p) => cdpDrag(p),
  'cdp.key': (p) => cdpKey(p),
  'cdp.type': (p) => cdpType(p),
  'cdp.wheel': (p) => cdpWheel(p),
  'cdp.uploadFiles': (p) => cdpUploadFiles(p),
  'cdp.hold': (p) => cdpHold(p, true),
  'cdp.release': (p) => cdpHold(p, false),
  'network.arm': (p) => networkArm(p),
  'network.take': (p) => networkTake(p),
  'network.body': (p) => networkBody(p),
};

async function dispatch(message) {
  const handler = RPC_HANDLERS[message.method];
  if (!handler) fail('bad_params', `Unknown Optics Chrome Bridge method: ${message.method}`);
  await ensureIdentity();
  if (!controlEnabled && message.method !== 'bridge.reload') failPaused();
  const raw = message.params && typeof message.params === 'object' ? message.params : {};
  const minTimeout = message.method.startsWith('network.') ? 50 : 500;
  const timeoutMs = clampNumber(raw.timeoutMs, DEFAULT_TIMEOUT_MS, minTimeout, MAX_TIMEOUT_MS);
  const params = { ...raw, timeoutMs, deadline: Date.now() + timeoutMs };
  return withTimeout(handler(params), timeoutMs, `${message.method} did not finish within ${timeoutMs} ms`);
}

function failPaused() {
  fail('control_disabled', 'Optics control is paused in the extension popup for this profile');
}

function tabState(tabId) {
  let state = tabStates.get(tabId);
  if (!state) {
    state = {
      openDialog: null,
      lastDialogMessage: null,
      dialogWaiters: new Set(),
      policy: null,
      windowUntil: 0,
      owned: false,
      capture: false,
      openerTabId: null,
      notices: [],
      logs: [],
      nextLogSeq: 0,
    };
    tabStates.set(tabId, state);
  }
  return state;
}

function pushNotice(tabId, notice) {
  const state = tabState(tabId);
  state.notices.push(notice);
  while (state.notices.length > MAX_NOTICES) state.notices.shift();
}

function dropNotices(tabId, kind) {
  const state = tabStates.get(tabId);
  if (state) state.notices = state.notices.filter((notice) => notice.kind !== kind);
}

function takeNotices(tabId) {
  const state = tabStates.get(tabId);
  if (!state?.notices.length) return [];
  const out = state.notices;
  state.notices = [];
  return out;
}

function rememberClosed(tabId, openerTabId) {
  closedTabs.set(tabId, { openerTabId });
  while (closedTabs.size > MAX_CLOSED_TABS) closedTabs.delete(closedTabs.keys().next().value);
}

function onTabRemoved(tabId) {
  const state = tabStates.get(tabId);
  if (state && (state.owned || popupsSeen.has(tabId))) {
    const notice = { kind: 'closed', tabId, openerTabId: state.openerTabId };
    if (tabStates.has(state.openerTabId)) pushNotice(state.openerTabId, notice);
    rememberClosed(tabId, state.openerTabId);
  }
  popupsSeen.delete(tabId);
  forgetTab(tabId);
}

function forgetTab(tabId) {
  tabStates.delete(tabId);
  const session = debuggerSessions.get(tabId);
  clearTimeout(session?.idleTimer);
  debuggerSessions.delete(tabId);
}

function tabBrief(tab) {
  return {
    id: tab.id,
    windowId: tab.windowId,
    title: tab.title || '',
    url: tab.url || '',
    active: Boolean(tab.active),
    status: tab.status || '',
  };
}

async function anyTab() {
  const focused = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
  if (focused[0]) return focused[0];
  const current = await chrome.tabs.query({ active: true, currentWindow: true });
  if (current[0]) return current[0];
  const any = await chrome.tabs.query({});
  if (any[0]) return any[0];
  return fail('no_tab', 'No open Chrome tab found.');
}

function originOfUrl(rawUrl) {
  try {
    const parsed = new URL(String(rawUrl || ''));
    return parsed.protocol === 'http:' || parsed.protocol === 'https:' ? parsed.origin.toLowerCase() : null;
  } catch {
    return null;
  }
}

function originInList(rawUrl, allowed) {
  if (!Array.isArray(allowed) || !allowed.length) return true;
  const origin = originOfUrl(rawUrl);
  return Boolean(origin) && allowed.some((item) => String(item).toLowerCase() === origin);
}

function assertOriginAllowed(rawUrl, params) {
  const url = String(rawUrl || '');
  if (originInList(url, params?.allowedOrigins)) return;
  const origin = originOfUrl(url);
  fail('origin_blocked', `Origin ${origin || url || '(none)'} is not in allowed_origins.`, { url, origin: origin || '' });
}

async function resolveTab(params = {}, { checkOrigin = true } = {}) {
  let tab;
  if (params.tabId === undefined || params.tabId === null) {
    tab = await anyTab();
  } else {
    const tabId = Number(params.tabId);
    try {
      tab = await chrome.tabs.get(tabId);
    } catch {
      return fail('no_tab', `Tab ${tabId} is closed.`, { tabId, ...closedTabs.get(tabId) });
    }
  }
  if (checkOrigin) assertOriginAllowed(tab.url || tab.pendingUrl || '', params);
  return tab;
}

async function assertScriptable(tab) {
  const url = String(tab.url || tab.pendingUrl || '');
  if (/^https?:/i.test(url)) return;
  if (!/^file:/i.test(url)) {
    fail('not_scriptable', `Tab ${tab.id} shows ${url || 'a browser page'}, which extensions cannot script. Open an http(s) page in it first.`, { tabId: tab.id });
  }
  if (!(await chrome.extension.isAllowedFileSchemeAccess())) {
    fail('not_scriptable', `Tab ${tab.id} shows a file: page. Turn on "Allow access to file URLs" for Optics Chrome Bridge in the browser's extensions page.`, { tabId: tab.id });
  }
}

async function scriptableTab(params) {
  const tab = await resolveTab(params);
  await assertScriptable(tab);
  return tab;
}

function frameIdOf(params) {
  return Number(params.frameId || 0);
}

async function bridgeInfo(params) {
  const id = await ensureIdentity();
  const tabs = await chrome.tabs.query({});
  const info = {
    instanceId: id.instanceId,
    label: profileLabel,
    extensionId: chrome.runtime.id,
    version: BRIDGE_VERSION,
    tabsCount: tabs.length,
    debuggerApiAvailable: Boolean(chrome.debugger),
    background: true,
  };
  if (params.viewport === true) info.viewport = await measuredViewport(await resolveTab(params));
  return info;
}

function bridgeReload() {
  setTimeout(() => chrome.runtime.reload(), 100);
  return { reloading: true, version: BRIDGE_VERSION };
}

function notifyProfileUpdate() {
  try {
    port?.postMessage({ type: 'profile.update', instanceId, label: profileLabel, controlEnabled });
  } catch {
    // Not connected; the next hello carries the latest label and control state.
  }
}

async function setLabel(newLabel) {
  profileLabel = String(newLabel || '').trim().slice(0, 48);
  await chrome.storage.local.set({ opticsProfileLabel: profileLabel });
  notifyProfileUpdate();
  return { instanceId, label: profileLabel };
}

async function setControl(enabled) {
  controlEnabled = Boolean(enabled);
  if (!controlEnabled) controlEpoch += 1;
  await chrome.storage.local.set({ opticsControlEnabled: controlEnabled });
  if (!controlEnabled) {
    await revokeDialogControl();
    await revokeNetworkCapture();
    await Promise.all([...debuggerSessions.keys()].map(dropHolds));
  }
  refreshBadge();
  notifyProfileUpdate();
  return { instanceId, controlEnabled };
}

// A run cannot disarm its tabs while the profile is paused, so the pause does.
async function revokeDialogControl() {
  await Promise.all([...tabStates].map(async ([tabId, state]) => {
    if (!state.policy && state.windowUntil <= Date.now()) return;
    state.windowUntil = 0;
    await applyPolicy(tabId, null).catch(() => {});
  }));
}

// Nor can it hand back a tab whose responses it reads: the pause ends each capture and drops what it kept.
async function revokeNetworkCapture() {
  await Promise.all([...debuggerSessions.keys()].map((tabId) => disarmNetwork(tabId).catch(() => {})));
}

async function tabsList() {
  const tabs = await chrome.tabs.query({});
  return tabs.map(tabBrief);
}

async function activeTab(params = {}) {
  const tab = await anyTab();
  assertOriginAllowed(tab.url || tab.pendingUrl || '', params);
  return { tab: tabBrief(tab) };
}

async function tabSelect(params) {
  if (params.tabId === undefined || params.tabId === null) fail('bad_params', 'tabId is required');
  const tab = await resolveTab(params);
  const updated = await chrome.tabs.update(tab.id, { active: true });
  if (!params.background) await chrome.windows.update(updated.windowId, { focused: true }).catch(() => {});
  return { tab: tabBrief(updated) };
}

// Nothing of a run stays on a tab it hands back, or on one a run left with no teardown: the user's next
// dialog, popup or log there is not a run's, and the next run starts with an empty queue.
async function releaseTab(tabId) {
  const state = tabStates.get(tabId);
  if (!state) return;
  if (state.policy) await applyPolicy(tabId, null).catch(() => {});
  await disarmNetwork(tabId);
  await dropHolds(tabId);
  tabStates.delete(tabId);
}

async function tabOwn(params, owned) {
  const tab = await resolveTab(params, { checkOrigin: owned });
  if (!owned || params.fresh === true) await releaseTab(tab.id);
  const state = owned ? tabState(tab.id) : RELEASED;
  if (owned) {
    state.owned = true;
    state.capture = params.capture === true;
  }
  await sendControl({ tabId: tab.id, allFrames: true }, controlDetail(state));
  return { tabId: tab.id, owned, capture: state.capture };
}

async function checkTabComplete(tabId) {
  const tab = await chrome.tabs.get(tabId).catch(() => null);
  return { done: !tab || tab.status === 'complete', exists: Boolean(tab) };
}

function waitForTabLoad(tabId, timeoutMs) {
  let cancel = () => {};
  const startedAt = Date.now();
  const promise = new Promise((resolve) => {
    let sawLoading = false;
    let committed = false;
    let finished = false;
    const onCommitted = (details) => {
      if (details.tabId === tabId && details.frameId === 0) committed = true;
    };
    const finish = async (loaded) => {
      if (finished) return;
      finished = true;
      clearInterval(poll);
      chrome.tabs.onUpdated.removeListener(listener);
      chrome.webNavigation.onCommitted.removeListener(onCommitted);
      const tab = await chrome.tabs.get(tabId).catch(() => null);
      resolve({ loaded, committed, waitedMs: Date.now() - startedAt, tab });
    };
    const listener = (id, changeInfo) => {
      if (id !== tabId) return;
      if (changeInfo.status === 'loading') sawLoading = true;
      if (changeInfo.status === 'complete') void finish(true);
    };
    const poll = setInterval(async () => {
      const elapsed = Date.now() - startedAt;
      if (elapsed >= timeoutMs) return finish(false);
      if (!sawLoading && elapsed < 250) return;
      const status = await checkTabComplete(tabId);
      if (status.done) void finish(status.exists);
    }, 80);
    chrome.tabs.onUpdated.addListener(listener);
    chrome.webNavigation.onCommitted.addListener(onCommitted);
    cancel = () => { void finish(false); };
  });
  promise.cancel = () => cancel();
  return promise;
}

async function loadOutcome(tabId, load) {
  const outcome = await orDialog(tabId, load);
  if (outcome.dialog) load.cancel();
  const tab = outcome.tab || await chrome.tabs.get(tabId);
  return { tab: tabBrief(tab), loaded: Boolean(outcome.loaded), committed: Boolean(outcome.committed), waitedMs: outcome.waitedMs, dialog: outcome.dialog };
}

async function navigateAndWait(tabId, params, action) {
  const load = waitForTabLoad(tabId, remainingMs(params));
  try {
    await action();
  } catch (error) {
    load.cancel();
    throw error;
  }
  return loadOutcome(tabId, load);
}

// The blank tab's own load ends first, or its end would read as the end of the URL's load.
async function blankLoaded(tabId) {
  for (let tries = 0; tries < 25 && !(await checkTabComplete(tabId)).done; tries += 1) await delay(20);
}

async function tabCreate(params) {
  if (params.url) assertOriginAllowed(params.url, params);
  // With network capture the tab opens blank and is armed before it loads, so the requests of the load count.
  const network = params.url && params.network && typeof params.network === 'object' ? params.network : null;
  // What the run holds on its tabs is in force on this one before it loads, for the same reason.
  const holds = params.url && Array.isArray(params.holds) ? params.holds : [];
  const blank = network || holds.length;
  const options = { active: params.active !== false };
  if (params.url) options.url = blank ? 'about:blank' : params.url;
  const created = await chrome.tabs.create(options);
  // The run's from its first moment: a popup that the page opens while it loads is the run's too.
  tabState(created.id).owned = true;
  if (!params.url) return { tab: tabBrief(created), loaded: true };
  try {
    let armed = {};
    if (blank) await blankLoaded(created.id);
    for (const hold of holds) await cdpHold({ ...hold, tabId: created.id }, true); // NOSONAR: the holds go on in the order the run took them.
    if (network) {
      // A tab Chrome lets no extension debug still loads; the run learns why its responses cannot be read.
      armed = await armNetwork(created.id, { ...network, allowedOrigins: params.allowedOrigins }).then(
        (value) => ({ network: value }),
        (error) => ({ networkError: chromeErrorText(error) }),
      );
    }
    const result = blank
      ? await navigateAndWait(created.id, params, () => chrome.tabs.update(created.id, { url: params.url }))
      : await loadOutcome(created.id, waitForTabLoad(created.id, remainingMs(params)));
    assertOriginAllowed(result.tab?.url || params.url, params);
    return { ...result, ...armed };
  } catch (error) {
    // The caller learns the tab's id only from the result, so a tab that fails here would stay open with no owner.
    await tabClose({ tabId: created.id }).catch(() => {});
    throw error;
  }
}

let closeQueue = Promise.resolve();
function tabClose(params) {
  const run = closeQueue.then(() => closeOneTab(params));
  closeQueue = run.catch(() => {});
  return run;
}

async function closeOneTab(params) {
  if (params.tabId === undefined || params.tabId === null) fail('bad_params', 'tabId is required');
  const tabId = Number(params.tabId);
  const tab = await chrome.tabs.get(tabId).catch(() => null);
  if (!tab) {
    forgetTab(tabId);
    return { closed: true, alreadyClosed: true, tabId };
  }
  const windows = await chrome.windows.getAll({ populate: true, windowTypes: ['normal'] });
  const last = windows.length === 1 && windows[0].id === tab.windowId && windows[0].tabs.length === 1;
  const blank = last ? await chrome.tabs.create({ windowId: tab.windowId, active: false }) : null;
  forgetTab(tab.id);
  await chrome.tabs.remove(tab.id);
  return { closed: true, tab: tabBrief(tab), blankTabId: blank?.id || null };
}

async function tabBack(params) {
  const tab = await scriptableTab(params);
  return navigateAndWait(tab.id, params, () => executeContent(tab.id, 0, 'historyBack'));
}

async function pageNavigate(params) {
  if (!params.url) fail('bad_params', 'url is required');
  assertOriginAllowed(params.url, params);
  const tab = await resolveTab(params, { checkOrigin: false });
  const result = await navigateAndWait(tab.id, params, () => chrome.tabs.update(tab.id, { url: params.url }));
  assertOriginAllowed(result.tab?.url || params.url, params);
  return result;
}

function controlDetail(state) {
  return JSON.stringify({
    windowMs: Math.max(0, state.windowUntil - Date.now()),
    policy: state.policy,
    capture: state.capture,
  });
}

function openActionWindow(tabId) {
  const state = tabState(tabId);
  state.windowUntil = Date.now() + AGENT_WINDOW_MS;
  return controlDetail(state);
}

async function sendControl(target, control) {
  try {
    await chrome.scripting.executeScript({
      target,
      func: (controlEvent, detail) => {
        document.dispatchEvent(new CustomEvent(controlEvent, { detail }));
      },
      args: [CONTROL_EVENT, control],
      world: 'MAIN',
      injectImmediately: true,
    });
  } catch {
    // Non-injectable pages have no hook to control.
  }
}

function needsControl(state) {
  return Boolean(state && (state.policy || state.capture || state.windowUntil > Date.now()));
}

function onNavigationCommitted(details) {
  const state = tabStates.get(details.tabId);
  if (!needsControl(state)) return;
  void sendControl({ tabId: details.tabId, frameIds: [details.frameId] }, controlDetail(state));
}

async function injectBridge(target) {
  await Promise.all([
    chrome.scripting.executeScript({ target, files: [POPUP_DOM_FILE, VISIBLE_RECTS_FILE, CONTENT_SCRIPT_FILE] }),
    // Tabs opened before the extension loaded have no static hook yet.
    chrome.scripting.executeScript({ target, files: [PAGE_HOOK_FILE], world: 'MAIN' }).catch(() => {}),
    chrome.scripting.executeScript({ target, files: [DIALOG_RELAY_FILE] }).catch(() => {}),
  ]);
}

async function callBridgeMethod(methodName, methodArgs, version, controlEvent, controlDetailText) {
  const bridge = globalThis.__opticsChromeBridge;
  if (bridge?.version !== version || !bridge.alive()) return { __opticsBridgeMissing: true };
  if (controlDetailText) document.dispatchEvent(new CustomEvent(controlEvent, { detail: controlDetailText }));
  try {
    return { value: await bridge[methodName](...methodArgs) };
  } catch (error) {
    return { __opticsError: { ...error.data, code: error.code ?? 'internal', message: String(error.message ?? error) } };
  }
}

function contentCall(target, method, args, control) {
  return chrome.scripting.executeScript({
    target,
    func: callBridgeMethod,
    args: [method, args, BRIDGE_VERSION, CONTROL_EVENT, control || null],
  });
}

const isMissing = (entry) => entry?.result?.__opticsBridgeMissing === true;

function unwrapFrame(entry) {
  const failure = entry?.result?.__opticsError;
  if (failure) {
    const { code, message, ...data } = failure;
    throw new BridgeError(code, message, data);
  }
  return entry?.result?.value;
}

async function callWithReinject(target, method, args, control) {
  const results = await contentCall(target, method, args, control);
  if (!results.some(isMissing)) return results;
  await injectBridge(target);
  const retried = await contentCall(target, method, args, control);
  if (isMissing(retried.find((entry) => (entry.frameId || 0) === (target.frameIds?.[0] || 0)))) {
    fail('version_skew', 'The page still runs an older Optics content script. Reload the tab, or run "optics chrome setup" and reload the extension.');
  }
  return retried.filter((entry) => !isMissing(entry));
}

async function executeContent(tabId, frameId, method, args = [], control = undefined) {
  await throwIfDialogPending(tabId);
  const target = { tabId, frameIds: [frameId] };
  const results = await raceDialog(tabId, callWithReinject(target, method, args, control));
  return unwrapFrame(results[0]);
}

async function executeContentAllFrames(tabId, method, args = []) {
  await throwIfDialogPending(tabId);
  const target = { tabId, allFrames: true };
  const results = await raceDialog(tabId, callWithReinject(target, method, args, controlDetail(tabState(tabId))));
  return results.map((entry) => ({ frameId: entry.frameId || 0, result: unwrapFrame(entry) }));
}

function dialogSignal(state) {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  state.dialogWaiters.add(resolve);
  return { promise, cancel: () => state.dialogWaiters.delete(resolve) };
}

async function orDialog(tabId, promise) {
  const state = tabState(tabId);
  if (state.openDialog) return { dialog: dialogBrief(state.openDialog) };
  const signal = dialogSignal(state);
  try {
    return await Promise.race([promise, signal.promise.then((dialog) => ({ dialog: dialogBrief(dialog) }))]);
  } finally {
    signal.cancel();
  }
}

function dialogBrief(dialog) {
  return { dialogType: dialog.type, dialogMessage: dialog.message };
}

function dialogOpenError(tabId, dialog, hint) {
  return new BridgeError(
    'dialog_open',
    `A ${dialog.dialogType} dialog is open in tab ${tabId}: ${JSON.stringify(dialog.dialogMessage)}. ${hint}`,
    dialog,
  );
}

const DIALOG_HINT = 'Run Handle Dialogs before the step that opens it, or answer it in the browser.';

async function raceDialog(tabId, promise) {
  const outcome = await orDialog(tabId, promise.then((value) => ({ value })));
  if (outcome.dialog) throw dialogOpenError(tabId, outcome.dialog, DIALOG_HINT);
  return outcome.value;
}

function rendererAnswers(tabId, frameId) {
  const probe = chrome.scripting.executeScript({ target: { tabId, frameIds: [frameId] }, func: () => true, injectImmediately: true })
    .then(() => true, () => true);
  return Promise.race([probe, delay(DIALOG_PROBE_MS).then(() => false)]);
}

// The hook's "closed" report is lost when a page forges an "opening" event or
// the tab reloads while the dialog shows, so ask the renderer before failing.
async function blockingDialog(tabId) {
  const state = tabStates.get(tabId);
  const open = state?.openDialog;
  if (!open) return null;
  if (await rendererAnswers(tabId, open.frameId || 0)) {
    if (state.openDialog === open) state.openDialog = null;
    return null;
  }
  return open;
}

async function throwIfDialogPending(tabId) {
  const open = await blockingDialog(tabId);
  if (open) throw dialogOpenError(tabId, dialogBrief(open), DIALOG_HINT);
}

function watchNavigation(tabId, frameId) {
  const frames = new Set([0, frameId]);
  const watch = { started: false, committed: false, closed: false, gone: false, pending: null, url: null, error: null };
  let finish;
  let left;
  let underWay = 0;
  let resume = null;
  // pending is a promise while a navigation may still replace the page; it ends when none is under way.
  const began = () => {
    underWay += 1;
    watch.pending ??= new Promise((resolve) => { resume = resolve; });
  };
  const ended = (all) => {
    underWay = all ? 0 : Math.max(0, underWay - 1);
    if (underWay) return;
    resume?.();
    resume = null;
    watch.pending = null;
  };
  watch.end = new Promise((resolve) => { finish = resolve; });
  // The page that took the action is gone: a new document, Chrome's error page or a closed tab.
  watch.whenGone = new Promise((resolve) => { left = resolve; });
  const leave = () => {
    watch.gone = true;
    left();
  };
  const handlers = {
    onBeforeNavigate(details) {
      watch.started = true;
      watch.url = details.url;
      began();
    },
    onCommitted(details) {
      watch.started = true;
      watch.committed = true;
      watch.url = details.url;
      finish();
      leave();
      ended(true);
    },
    // A download or a 204 reply ends the navigation and keeps the page, so the action goes on there.
    onErrorOccurred(details) {
      if (!watch.started) return;
      watch.error = details.error;
      finish();
      if (details.error !== 'net::ERR_ABORTED') leave();
      ended(false);
    },
  };
  const listeners = Object.entries(handlers).map(([name, handle]) => {
    const listener = (details) => {
      if (details.tabId === tabId && frames.has(details.frameId)) handle(details);
    };
    chrome.webNavigation[name].addListener(listener);
    return [name, listener];
  });
  const onRemoved = (removedId) => {
    if (removedId !== tabId) return;
    watch.closed = true;
    finish();
    leave();
    ended(true);
  };
  chrome.tabs.onRemoved.addListener(onRemoved);
  watch.stop = () => {
    for (const [name, listener] of listeners) chrome.webNavigation[name].removeListener(listener);
    chrome.tabs.onRemoved.removeListener(onRemoved);
  };
  return watch;
}

async function settleAction(action, watch) {
  const outcome = { value: null, failure: null };
  await Promise.race([
    Promise.resolve().then(() => action(watch)).then(
      (value) => { outcome.value = value; },
      (error) => {
        if (error?.code === 'dialog_open') outcome.value = { dialog: error.data };
        else outcome.failure = error;
      },
    ),
    watch.whenGone,
  ]);
  return outcome;
}

const frameRemoved = (error) => !(error instanceof BridgeError) && toWireError(error).code === 'element_gone';
const actionEnded = (watch) => watch.committed || watch.closed;

// Chrome may fail the call when a commit removes the frame, or a handler
// closes the tab, and that event reaches the worker at about the same time.
async function rethrowUnlessEnded(failure, watch) {
  if (!actionEnded(watch) && (watch.started || frameRemoved(failure))) await waitAtMost(watch.end, DIALOG_ACTION_GRACE_MS);
  if (!actionEnded(watch)) throw failure;
}

function closedTabTail(tabId) {
  const closed = closedTabs.get(tabId);
  return { navigated: false, tab: null, notices: closed ? [{ kind: 'closed', tabId, ...closed }] : [] };
}

async function waitForActionLoad(tabId, watch, params) {
  await waitAtMost(watch.end, remainingMs(params));
  const left = Math.min(remainingMs(params), ACTION_LOAD_CAP_MS);
  if (left <= 0) {
    // The navigation outlasted the call: a load wait with no time would only spend the reply's margin.
    const open = tabState(tabId).openDialog;
    return open ? dialogBrief(open) : null;
  }
  const load = waitForTabLoad(tabId, left);
  const outcome = await orDialog(tabId, load);
  if (outcome.dialog) load.cancel();
  return outcome.dialog || null;
}

// A click or submit that loads a new document unloads the content script
// before it replies, and Chrome then never settles executeScript. Watch the
// main frame and the acting frame, end the action when that navigation
// commits or fails, and report it: a timeout here invites a retry that
// submits the form twice.
async function runPageAction(tabId, frameId, params, action) {
  const watch = watchNavigation(tabId, frameId);
  try {
    const outcome = await settleAction(action, watch);
    if (outcome.failure) await rethrowUnlessEnded(outcome.failure, watch);
    if (watch.closed) return closedTabTail(tabId);
    const value = { ...outcome.value };
    if (watch.started && !value.dialog) {
      const dialog = await waitForActionLoad(tabId, watch, params);
      if (dialog) value.dialog = dialog;
    }
    const fresh = await chrome.tabs.get(tabId).catch(() => null);
    return { ...value, navigated: watch.committed, tab: fresh ? tabBrief(fresh) : null, notices: takeNotices(tabId) };
  } finally {
    watch.stop();
  }
}

function shiftRect(rect, offset) {
  return {
    ...rect,
    x: Math.round(rect.x * offset.scaleX + offset.x),
    y: Math.round(rect.y * offset.scaleY + offset.y),
    width: Math.round(rect.width * offset.scaleX),
    height: Math.round(rect.height * offset.scaleY),
  };
}

async function frameTree(tabId) {
  const frames = await chrome.webNavigation.getAllFrames({ tabId });
  return new Map((frames || []).map((frame) => [frame.frameId, frame.parentFrameId]));
}

const RELEASED = { windowUntil: 0, policy: null, capture: false };
const TOP_FRAME = { x: 0, y: 0, scaleX: 1, scaleY: 1, prefix: '', view: true };

// The part of a frame's own window that the screen shows through its iframe and every iframe above it, or null.
function viewThrough(outer, box) {
  if (!outer || !box.shown) return null;
  const [left, top, right, bottom] = outer === true
    ? box.shown
    : box.shown.map((edge, side) => (side < 2 ? Math.max(edge, outer[side]) : Math.min(edge, outer[side])));
  if (right <= left || bottom <= top) return null;
  return [(left - box.x) / box.scaleX, (top - box.y) / box.scaleY, (right - box.x) / box.scaleX, (bottom - box.y) / box.scaleY];
}

// Content scripts measure in their own frame's viewport; CDP input and the
// screenshot use the top frame's, so add each ancestor <iframe>'s content box
// at the scale its page draws it. The prefix is the frame= steps that name
// the frame from the top document, or null when an iframe on the way has no
// locator of its own.
function frameOffsetResolver(tabId, parents) {
  const offsets = new Map([[0, TOP_FRAME]]);
  const childBox = async (parentId, frameId) => {
    const index = await executeContent(tabId, frameId, 'frameIndex');
    return executeContent(tabId, parentId, 'childFrameBox', [index]);
  };
  const resolveOffset = async (frameId) => {
    const parentId = parents.get(frameId);
    const parentOffset = parentId === undefined || parentId < 0 ? null : await offsetOf(parentId);
    const box = parentOffset && await childBox(parentId, frameId);
    return box
      ? {
        x: parentOffset.x + box.x * parentOffset.scaleX,
        y: parentOffset.y + box.y * parentOffset.scaleY,
        scaleX: parentOffset.scaleX * box.scaleX,
        scaleY: parentOffset.scaleY * box.scaleY,
        prefix: parentOffset.prefix === null || !box.css ? null : `${parentOffset.prefix}frame=css=${box.css} >> `,
        view: viewThrough(parentOffset.view, box),
      }
      : null;
  };
  const offsetOf = (frameId) => {
    if (offsets.has(frameId)) return offsets.get(frameId);
    // Share the in-flight promise, so parallel callers do not measure the same ancestors again.
    const pending = resolveOffset(frameId).catch((error) => {
      offsets.delete(frameId);
      throw error;
    });
    offsets.set(frameId, pending);
    return pending;
  };
  return offsetOf;
}

// A press lands on what the top document shows at the point, and a frame's
// own hit test stops at the frame, so each document above it must show its
// child frame there.
async function pointInTopFrame(tabId, frameId, point) {
  if (frameId === 0) return point;
  const parents = await frameTree(tabId);
  let at = point;
  for (let id = frameId; id !== 0; id = parents.get(id)) {
    const parentId = parents.get(id);
    const shown = parentId !== undefined && parentId >= 0;
    at = shown ? await executeContent(tabId, parentId, 'pointThroughFrame', [await executeContent(tabId, id, 'frameIndex'), at]) : null; // NOSONAR: each frame step depends on the previous round-trip.
    if (!at) fail('element_gone', `Frame ${frameId} is no longer shown in tab ${tabId}.`);
  }
  return at;
}

async function childAt(tabId, parents, frameId, index) {
  for (const [id, parentId] of parents) {
    if (parentId !== frameId) continue;
    // A child that cannot run scripts, such as an error page, is not the frame a step names.
    if (await executeContent(tabId, id, 'frameIndex').catch(() => -1) === index) return id;
  }
  return null;
}

// The frame that frame= steps name, one iframe at a time from the top document, or null.
async function namedFrame(tabId, steps) {
  const parents = await frameTree(tabId);
  let frameId = 0;
  for (const step of steps) {
    const index = await executeContent(tabId, frameId, 'childFrameIndex', [step]);
    frameId = index < 0 ? null : await childAt(tabId, parents, frameId, index);
    if (frameId === null) return null;
  }
  return frameId;
}

async function locateIn(tabId, steps, query) {
  if (!steps.length) return executeContentAllFrames(tabId, 'locateElements', [query]);
  const frameId = await namedFrame(tabId, steps);
  if (frameId === null) return [];
  return [{ frameId, result: await executeContent(tabId, frameId, 'locateElements', [query]) }];
}

// A frame knows only its own window: one that has a match looks again in the part of that window which the
// screen shows through every iframe above it.
async function shownInFrame(tabId, frame, query, view) {
  if (frame.frameId === 0 || !frame.result?.elements?.length) return frame.result;
  return view ? executeContent(tabId, frame.frameId, 'locateElements', [{ ...query, onScreen: view }]) : null;
}

async function pageLocate(params) {
  const tab = await scriptableTab(params);
  const { frames: steps = [], ...query } = params.query || {};
  const frames = await locateIn(tab.id, steps, query);
  const offsetOf = frames.some((frame) => frame.frameId !== 0)
    ? frameOffsetResolver(tab.id, await frameTree(tab.id))
    : async () => TOP_FRAME;
  const elements = [];
  let total = 0;
  const settled = await Promise.all(frames.map(async (frame) => {
    const offset = await offsetOf(frame.frameId);
    if (!offset) return null;
    const result = query.onScreen ? await shownInFrame(tab.id, frame, query, offset.view) : frame.result;
    return { frame, offset, result };
  }));
  for (const item of settled) {
    if (!item) continue;
    const { frame, offset, result } = item;
    total += result?.total || 0;
    for (const el of result?.elements || []) elements.push({ ...el, frameId: frame.frameId, rect: shiftRect(el.rect, offset) });
  }
  return { total, elements };
}

// Each child frame's document, with where its iframe sits among its parent's, for the caller to nest.
async function pageSource(params) {
  const tab = await scriptableTab(params);
  const frames = await executeContentAllFrames(tab.id, 'getPageSource');
  const top = frames.find((frame) => frame.frameId === 0)?.result || { html: '' };
  if (frames.length === 1) return top;
  const parents = await frameTree(tab.id);
  const children = [];
  const settled = await Promise.all(frames.map(async (frame) => {
    const parentId = parents.get(frame.frameId);
    if (frame.frameId === 0 || parentId === undefined || parentId < 0) return null;
    const index = await executeContent(tab.id, frame.frameId, 'frameIndex');
    return { frameId: frame.frameId, parentId, index, html: frame.result?.html || '', iframes: frame.result?.iframes || [] };
  }));
  children.push(...settled.filter(Boolean));
  return { ...top, frames: children };
}

function placedRow(row, offset, viewport) {
  const b = row.bounds;
  const bounds = {
    x1: Math.round(b.x1 * offset.scaleX + offset.x),
    y1: Math.round(b.y1 * offset.scaleY + offset.y),
    x2: Math.round(b.x2 * offset.scaleX + offset.x),
    y2: Math.round(b.y2 * offset.scaleY + offset.y),
  };
  const inFrame = (locator) => (locator && offset.prefix !== null ? offset.prefix + locator : '');
  const placed = { ...row, bounds, loc: inFrame(row.loc), xpath: inFrame(row.xpath) };
  if (bounds.x2 < 0 || bounds.y2 < 0 || bounds.x1 > viewport.width || bounds.y1 > viewport.height) placed.offscreen = true;
  return placed;
}

async function pageInteractive(params) {
  const tab = await scriptableTab(params);
  const frames = await executeContentAllFrames(tab.id, 'getInteractiveElements', [{
    filterConfig: params.filterConfig || null,
    compact: Boolean(params.compact),
  }]);
  const top = frames.find((frame) => frame.frameId === 0)?.result || { elements: [], viewport: { width: Infinity, height: Infinity } };
  if (frames.length === 1) return top;
  const offsetOf = frameOffsetResolver(tab.id, await frameTree(tab.id));
  const elements = [...top.elements];
  const placed = await Promise.all(frames.map(async (frame) => {
    const offset = frame.frameId === 0 ? null : await offsetOf(frame.frameId);
    if (!offset) return [];
    return (frame.result?.elements || []).map((row) => placedRow(row, offset, top.viewport));
  }));
  elements.push(...placed.flat());
  return { ...top, elements: elements.slice(0, 400) };
}

function repeatOf(params, name = 'repeat') {
  return Math.round(clampNumber(params[name], 1, 1, MAX_REPEAT));
}

async function pageClick(params) {
  const tab = await scriptableTab(params);
  const frameId = frameIdOf(params);
  if (params.trusted === true) return trustedClick(tab.id, frameId, params);
  // A popup that Chrome blocked before this press is not this press's.
  dropNotices(tab.id, 'popupBlocked');
  if (frameId !== 0) {
    const point = await executeContent(tab.id, frameId, 'actionPoint', [params.target], openActionWindow(tab.id));
    await pointInTopFrame(tab.id, frameId, point);
  }
  return runPageAction(tab.id, frameId, params, () => executeContent(
    tab.id,
    frameId,
    'clickTarget',
    [params.target, { repeat: repeatOf(params) }],
    openActionWindow(tab.id),
  ));
}

async function trustedClick(tabId, frameId, params) {
  await steadyViewport(tabId);
  const point = await executeContent(tabId, frameId, 'actionPoint', [params.target], openActionWindow(tabId));
  const at = await pointInTopFrame(tabId, frameId, point);
  return clickAt(tabId, params, { x: at.x, y: at.y, repeat: repeatOf(params) });
}

async function pageActionPoint(params) {
  const tab = await scriptableTab(params);
  const frameId = frameIdOf(params);
  await steadyViewport(tab.id);
  const point = await executeContent(tab.id, frameId, 'actionPoint', [params.target, { scroll: params.scroll !== false, toFileField: Boolean(params.toFileField) }], openActionWindow(tab.id));
  const at = await pointInTopFrame(tab.id, frameId, point);
  return { x: Math.round(at.x), y: Math.round(at.y), target: point.target };
}

async function pageType(params) {
  const tab = await scriptableTab(params);
  const frameId = frameIdOf(params);
  return runPageAction(tab.id, frameId, params, () => executeContent(
    tab.id,
    frameId,
    'typeIntoTarget',
    [params.target || null, { text: String(params.text ?? ''), replace: Boolean(params.replace), focusOnly: params.focusOnly === true }],
    openActionWindow(tab.id),
  ));
}

async function pageClear(params) {
  const tab = await scriptableTab(params);
  return executeContent(tab.id, frameIdOf(params), 'clearTarget', [params.target || null], openActionWindow(tab.id));
}

async function pageSelectOption(params) {
  const tab = await scriptableTab(params);
  return executeContent(tab.id, frameIdOf(params), 'selectOptionTarget', [params.target, params.option], openActionWindow(tab.id));
}

async function pageGetText(params) {
  const tab = await scriptableTab(params);
  return executeContent(tab.id, frameIdOf(params), 'getTextTarget', [params.target]);
}

async function pageElementState(params) {
  const tab = await scriptableTab(params);
  return executeContent(tab.id, frameIdOf(params), 'getElementState', [params.target]);
}

async function pageScroll(params) {
  const tab = await scriptableTab(params);
  const args = [{ dx: Number(params.dx || 0), dy: Number(params.dy || 0), target: params.target || null }];
  return executeContent(tab.id, frameIdOf(params), 'scrollPage', args, openActionWindow(tab.id));
}

async function pagePopupDom(params) {
  const tab = await scriptableTab(params);
  return { snapshot: await executeContent(tab.id, 0, 'readPopupDom') };
}

async function pageWaitUntilIdle(params) {
  const tab = await scriptableTab(params);
  const options = { idleMs: params.idleMs ?? 300, timeoutMs: remainingMs(params) };
  return executeContent(tab.id, 0, 'waitUntilIdle', [options]);
}

const FUNCTION_SOURCE = /^(?:async\s+)?(?:function\b|\([^)]*\)\s*=>|[\w$]+\s*=>)/;
const STATEMENT_SOURCE = /\breturn\b|\barguments\b|;/;

function scriptExpression(script, args) {
  const source = script.trim();
  const argList = JSON.stringify(args);
  if (FUNCTION_SOURCE.test(source)) return `(${source})(...${argList})`;
  if (STATEMENT_SOURCE.test(source)) return `(function () {\n${source}\n}).apply(null, ${argList})`;
  return source;
}

// Probes eval with a constant, so an EvalError the script itself throws is its error and not a reason to run it again.
async function evaluateInMainWorld(expression) {
  try {
    (0, eval)('0');
  } catch {
    return { blockedByCsp: true };
  }
  try {
    return { value: await (0, eval)(expression) };
  } catch (error) {
    return { error: error instanceof Error ? `${error.name}: ${error.message}` : String(error) };
  }
}

// CDP evaluation ignores the page's CSP, which blocks eval() on any page
// whose script-src lacks 'unsafe-eval'.
async function evaluateViaCdp(tabId, expression) {
  const reply = await withDebugger(tabId, (target) => cdpSend(target, 'Runtime.evaluate', {
    expression,
    awaitPromise: true,
    returnByValue: true,
    userGesture: true,
  }));
  if (reply.exceptionDetails) {
    const details = reply.exceptionDetails;
    fail('script_error', String(details.exception?.description || details.text || 'Script failed').split('\n')[0]);
  }
  return { result: reply.result?.value ?? null };
}

async function pageExecuteScript(params) {
  const tab = await scriptableTab(params);
  const expression = scriptExpression(String(params.script || ''), Array.isArray(params.args) ? params.args : []);
  await throwIfDialogPending(tab.id);
  await sendControl({ tabId: tab.id, allFrames: true }, openActionWindow(tab.id));
  const [entry] = await raceDialog(tab.id, chrome.scripting.executeScript({
    target: { tabId: tab.id },
    world: 'MAIN',
    func: evaluateInMainWorld,
    args: [expression],
  }));
  const outcome = entry?.result || {};
  if (outcome.blockedByCsp) return evaluateViaCdp(tab.id, expression);
  if (outcome.error) fail('script_error', outcome.error);
  return { result: outcome.value ?? null };
}

const LOG_LEVELS = new Set(['error', 'warning', 'info', 'debug']);
const LOG_SOURCES = new Set(['console', 'pageerror']);

function recordLog(state, entry) {
  if (!state.capture) return;
  if (!LOG_SOURCES.has(entry?.source) || !LOG_LEVELS.has(entry.level) || typeof entry.message !== 'string') return;
  state.logs.push({
    seq: state.nextLogSeq,
    source: entry.source,
    level: entry.level,
    message: entry.message.slice(0, 4000),
    ts: Number(entry.ts) || Date.now() / 1000,
  });
  state.nextLogSeq += 1;
  while (state.logs.length > MAX_LOGS_PER_TAB) state.logs.shift();
}

async function pageLogs(params) {
  const tab = await resolveTab(params);
  const state = tabState(tab.id);
  if (params.sinceSeq === null) return { entries: [], nextSeq: state.nextLogSeq };
  const since = requireNumber(params, 'sinceSeq');
  return { entries: state.logs.filter((entry) => entry.seq >= since), nextSeq: state.nextLogSeq };
}

async function ensureOffscreen() {
  try {
    await chrome.offscreen.createDocument({
      url: OFFSCREEN_FILE,
      reasons: ['CLIPBOARD'],
      justification: 'Read and write the clipboard for Optics clipboard keywords without needing page focus.',
    });
  } catch (error) {
    if (!/single offscreen document/i.test(String(error?.message))) throw error;
  }
}

// Page-side navigator.clipboard needs a focused document, which a run
// started from a terminal does not have; the offscreen document's
// execCommand copy/paste does not.
async function pageClipboard(params) {
  await ensureOffscreen();
  const reply = await chrome.runtime.sendMessage({
    type: 'opticsBridge.offscreen.clipboard',
    write: Boolean(params.write),
    text: String(params.text ?? ''),
  });
  if (!reply || reply.error) fail('internal', `Clipboard ${params.write ? 'write' : 'read'} failed: ${reply?.error || 'no reply'}`);
  return params.write ? { written: true } : { text: reply.text };
}

// Pages the extension cannot script (browser pages, error pages, file: without
// access) still have a size: the tab's, in CSS pixels at 100% zoom.
async function viewportOf(tab) {
  if (/^(https?|file):/i.test(String(tab.url || ''))) {
    const info = await executeContent(tab.id, 0, 'bridgeInfo').catch((error) => {
      if (error?.code === 'dialog_open') throw error;
      return null;
    });
    if (info?.viewport) return info.viewport;
  }
  return tab.width && tab.height ? { width: tab.width, height: tab.height, dpr: null } : null;
}

// A point read from a screenshot or from the window's size is pressed through the debugger, so both are read
// with its infobar in place. A tab that refuses the debugger is read as it is.
async function measuredViewport(tab) {
  await steadyViewport(tab.id).catch(() => {});
  return viewportOf(await chrome.tabs.get(tab.id).catch(() => tab));
}

async function pageScreenshot(params) {
  const tab = await resolveTab(params);
  if (tab.discarded) fail('not_scriptable', `Tab ${tab.id} is discarded and has no page to capture; select it in the browser to load it again.`, { tabId: tab.id });
  const viewport = await measuredViewport(tab);
  // A covered window gives captureVisibleTab nothing, and in background mode the run leaves the shown tab alone.
  const dataUrl = (!params.background && await captureOnScreen(tab)) || await captureViaCdp(tab.id);
  const scaled = await scaleToCssPng(dataUrl, viewport);
  return {
    tab: tabBrief(tab),
    base64: scaled.base64,
    width: scaled.width,
    height: scaled.height,
    cssViewport: viewport,
  };
}

let captureChain = Promise.resolve();
let lastCaptureAt = 0;

// captureVisibleTab allows two calls per second; space them out instead of falling back to CDP.
function captureVisibleTabSpaced(windowId) {
  const run = captureChain.then(async () => {
    const wait = lastCaptureAt + CAPTURE_SPACING_MS - Date.now();
    if (wait > 0) await delay(wait);
    lastCaptureAt = Date.now();
    return chrome.tabs.captureVisibleTab(windowId, { format: 'png' });
  });
  captureChain = run.catch(() => {});
  return run;
}

// captureVisibleTab captures whatever the window shows, so bring the tab to
// the front and trust the image only if the tab is still active afterwards.
async function captureOnScreen(tab) {
  const win = await chrome.windows.get(tab.windowId).catch(() => null);
  if (!win || win.state === 'minimized') return null;
  if (!tab.active) await chrome.tabs.update(tab.id, { active: true });
  const dataUrl = await captureVisibleTabSpaced(tab.windowId).catch(() => null);
  const after = await chrome.tabs.get(tab.id).catch(() => null);
  return after?.active ? dataUrl : null;
}

async function captureViaCdp(tabId) {
  const res = await withDebugger(tabId, (target) => withTimeout(
    cdpSend(target, 'Page.captureScreenshot', { format: 'png' }),
    CDP_SCREENSHOT_TIMEOUT_MS,
    `Timed out capturing a screenshot of tab ${tabId}`,
  ));
  if (!res?.data) fail('internal', 'CDP Page.captureScreenshot returned no data');
  return `data:image/png;base64,${res.data}`;
}

function bytesToBase64(bytes) {
  let binary = '';
  for (let i = 0; i < bytes.length; i += 0x8000) {
    binary += String.fromCodePoint(...bytes.subarray(i, i + 0x8000));
  }
  return btoa(binary);
}

async function renderScaledBitmap(bitmap, targetW, targetH) {
  const canvas = new OffscreenCanvas(targetW, targetH);
  canvas.getContext('2d').drawImage(bitmap, 0, 0, targetW, targetH);
  const out = await canvas.convertToBlob({ type: 'image/png' });
  return bytesToBase64(new Uint8Array(await out.arrayBuffer()));
}

async function scaleBitmapIfNeeded(dataUrl, rawBase64, targetW, targetH) {
  const bitmap = await createImageBitmap(await (await fetch(dataUrl)).blob());
  const sameSize = bitmap.width === targetW && bitmap.height === targetH;
  const base64 = sameSize ? rawBase64 : await renderScaledBitmap(bitmap, targetW, targetH);
  bitmap.close?.();
  return base64;
}

async function scaleToCssPng(dataUrl, viewport) {
  const rawBase64 = dataUrl.split(',', 2)[1];
  const targetW = Math.round(viewport?.width || 0);
  const targetH = Math.round(viewport?.height || 0);
  if (!targetW || !targetH) return { base64: rawBase64, width: targetW, height: targetH };
  return { base64: await scaleBitmapIfNeeded(dataUrl, rawBase64, targetW, targetH), width: targetW, height: targetH };
}

function dialogPolicy(params) {
  if (typeof params.accept !== 'boolean') fail('bad_params', 'accept must be true or false');
  if (params.promptText !== undefined && typeof params.promptText !== 'string') fail('bad_params', 'promptText must be a string');
  return params.promptText === undefined ? { accept: params.accept } : { accept: params.accept, promptText: params.promptText };
}

async function applyPolicy(tabId, policy) {
  const state = tabState(tabId);
  if (policy) await pinPageEvents(tabId);
  else await unpinPageEvents(tabId);
  if (policy && !controlEnabled) {
    // A pause that came while the pin waited found no policy on this tab to revoke.
    await unpinPageEvents(tabId);
    failPaused();
  }
  state.policy = policy;
  await sendControl({ tabId, allFrames: true }, controlDetail(state));
}

async function dialogArm(params) {
  const tab = await resolveTab(params);
  const policy = dialogPolicy(params);
  const open = await blockingDialog(tab.id);
  if (open) {
    throw dialogOpenError(tab.id, dialogBrief(open), 'It opened before Handle Dialogs, and Chrome lets the extension answer only dialogs that open after it. Answer it in the browser or reload the tab, then run Handle Dialogs again.');
  }
  await applyPolicy(tab.id, policy);
  return { armed: true, accept: policy.accept };
}

async function dialogDisarm(params) {
  const tab = await resolveTab(params, { checkOrigin: false });
  await applyPolicy(tab.id, null);
  return { armed: false };
}

async function dialogGet(params) {
  const tab = await resolveTab(params);
  const state = tabState(tab.id);
  const open = await blockingDialog(tab.id);
  return {
    openDialog: open ? dialogBrief(open) : null,
    lastMessage: state.lastDialogMessage,
    armed: Boolean(state.policy),
    notices: takeNotices(tab.id),
  };
}

// Page.handleJavaScriptDialog only answers dialogs that open while the Page
// domain is enabled, so an armed tab keeps its debugger session.
async function pinPageEvents(tabId) {
  const session = await attachDebuggerSession(tabId);
  session.pinned = true;
  clearTimeout(session.idleTimer);
  if (session.pageEnabled) return;
  try {
    await withTimeout(cdpSend(session.target, 'Page.enable'), PAGE_ENABLE_TIMEOUT_MS, `Page.enable timed out in tab ${tabId}`);
  } catch (error) {
    // No dialog can be answered without the Page domain, so the tab does not keep its debugger.
    session.pinned = false;
    touchDebugger(session);
    throw error;
  }
  session.pageEnabled = true;
}

async function unpinPageEvents(tabId) {
  const session = debuggerSessions.get(tabId);
  if (!session?.pinned) return;
  session.pinned = false;
  session.pageEnabled = false;
  await cdpSend(session.target, 'Page.disable').catch(() => {});
  touchDebugger(session);
}

function onDebuggerEvent(source, method, params) {
  if (method === 'Fetch.requestPaused') {
    answerPaused(source, params).catch(() => {});
    return;
  }
  if (NETWORK_EVENTS.has(method)) {
    keepNetworkEvent(source.tabId, method, params);
    return;
  }
  if (method !== 'Page.javascriptDialogOpening') return;
  const state = tabStates.get(source.tabId);
  if (!state?.policy) return;
  const command = { accept: state.policy.accept };
  if (params.type === 'prompt') command.promptText = state.policy.promptText ?? params.defaultPrompt ?? '';
  state.lastDialogMessage = params.message;
  chrome.debugger.sendCommand(source, 'Page.handleJavaScriptDialog', command).catch(() => {});
}

function cdpHealth() {
  return {
    debuggerApiAvailable: Boolean(chrome.debugger),
    attachedTabs: [...debuggerSessions.values()].filter((s) => !s.detaching).map((s) => s.tabId),
    pinnedTabs: [...debuggerSessions.values()].filter(held).map((s) => s.tabId),
    idleDetachMs: DEBUGGER_IDLE_MS,
  };
}

async function attachDebuggerSession(tabId) {
  if (!chrome.debugger) fail('internal', 'Chrome debugger API unavailable; reload the Optics Chrome Bridge extension.');
  const existing = debuggerSessions.get(tabId);
  if (existing?.detaching) await existing.detaching;
  const current = debuggerSessions.get(tabId);
  if (current) return current.ready;
  const session = {
    tabId, target: { tabId }, ready: null, idleTimer: null, pinned: false, pageEnabled: false, networkPinned: false, networkEnabled: false, fetchEnable: null, holds: new Map(), detaching: null,
  };
  debuggerSessions.set(tabId, session);
  session.ready = chrome.debugger.attach(session.target, DEBUGGER_PROTOCOL_VERSION).then(
    () => {
      session.attachedAt = Date.now();
      return session;
    },
    (error) => {
      debuggerSessions.delete(tabId);
      throw error;
    },
  );
  return session.ready;
}

// A tab keeps its debugger session while Handle Dialogs, Wait For Response or something a run holds needs it.
function held(session) {
  return session.pinned || session.networkPinned || session.holds.size > 0;
}

function touchDebugger(session) {
  clearTimeout(session.idleTimer);
  // A session the user cancelled is not the tab's any more: its timer would end the session that came after it.
  if (held(session) || debuggerSessions.get(session.tabId) !== session) return;
  session.idleTimer = setTimeout(() => detachDebugger(session.tabId), DEBUGGER_IDLE_MS);
}

// Keep the session in the map until detach finishes; an attach in that gap
// would fail with "Another debugger is already attached".
async function detachDebugger(tabId) {
  const session = debuggerSessions.get(tabId);
  if (!session || session.detaching || held(session)) return;
  clearTimeout(session.idleTimer);
  session.detaching = session.ready
    .then(() => chrome.debugger.detach(session.target))
    .catch(() => {})
    .finally(() => {
      if (debuggerSessions.get(tabId) === session) debuggerSessions.delete(tabId);
    });
  await session.detaching;
}

function onDebuggerDetach(source) {
  const session = debuggerSessions.get(source.tabId);
  if (!session) return;
  clearTimeout(session.idleTimer);
  debuggerSessions.delete(source.tabId);
}

async function withDebugger(tabId, run) {
  const session = await attachDebuggerSession(tabId);
  clearTimeout(session.idleTimer);
  try {
    return await run(session.target, session);
  } finally {
    touchDebugger(session);
  }
}

// A new debugger session slides Chrome's debugging infobar in, which moves
// bottom-anchored and centred content: measure a point for debugger input,
// and press one that was measured earlier, only after the bar has stopped.
function steadyViewport(tabId) {
  return withDebugger(tabId, async (_target, session) => {
    const wait = session.attachedAt + INFOBAR_SETTLE_MS - Date.now();
    if (wait > 0) await delay(wait);
  });
}

function cdpSend(target, method, params = {}) {
  return chrome.debugger.sendCommand(target, method, params);
}

function controlLive(epoch) {
  return controlEnabled && epoch === controlEpoch;
}

function restoreHold(session, key, existing, hold, epoch) {
  if (hold && existing && controlLive(epoch)) session.holds.set(key, existing);
  else session.holds.delete(key);
}

// Read and remember each fetch/XHR body as its response arrives, before a navigation can clear Chrome's inspector cache.
function fetchPatterns(session) {
  const patterns = session.fetchEnable ? (session.fetchEnable.patterns || [{ urlPattern: '*' }]) : [];
  if (!session.networkPinned) return patterns;
  const responsePatterns = ['Fetch', 'XHR']
    .filter((resourceType) => !patterns.some((pattern) => pattern.resourceType === resourceType && pattern.requestStage === 'Response'))
    .map((resourceType) => ({ resourceType, requestStage: 'Response' }));
  return [...patterns, ...responsePatterns];
}

async function syncFetch(session, { bestEffort = false } = {}) {
  const patterns = fetchPatterns(session);
  const command = patterns.length
    ? cdpSend(session.target, 'Fetch.enable', { ...(session.fetchEnable || {}), patterns })
    : cdpSend(session.target, 'Fetch.disable');
  return bestEffort ? command.catch(() => {}) : command;
}

async function runHoldCommand(session, method, args) {
  if (method === 'Fetch.enable' || method === 'Fetch.disable') {
    const previous = session.fetchEnable;
    session.fetchEnable = method === 'Fetch.enable' ? { ...(args || {}) } : null;
    try {
      return await syncFetch(session);
    } catch (error) {
      session.fetchEnable = previous;
      throw error;
    }
  }
  return cdpSend(session.target, method, args);
}

async function applyHold(target, session, { key, sig, data, commands, hold, epoch }) {
  const existing = session.holds.get(key);
  // Same commands are already in force (and some, like addVirtualAuthenticator, must not run twice); updated commands run.
  const toRun = hold && existing?.sig === sig ? [] : commands;
  if (hold) session.holds.set(key, { sig, data });
  else session.holds.delete(key);
  try {
    for (const [method, args] of toRun) await runHoldCommand(session, method, args); // NOSONAR: the commands of a hold run in order.
    if (hold && !controlLive(epoch)) failPaused();
  } catch (error) {
    restoreHold(session, key, existing, hold, epoch);
    throw error;
  }
  return { held: [...session.holds.keys()] };
}

// Run the commands that turn on, or off, what a run holds on a tab under `key`; `data` is what the tab keeps for it.
async function cdpHold(params, hold) {
  const epoch = controlEpoch;
  const tab = await resolveTab(params, { checkOrigin: hold });
  const commands = Array.isArray(params.commands) ? params.commands : [];
  if (!commands.every(([method]) => HELD_METHODS.has(method))) fail('bad_params', 'A tab holds only the commands of HELD_METHODS.');
  // A tab with no session holds nothing, and a session only to say so would show Chrome's infobar.
  if (!hold && !debuggerSessions.has(tab.id)) return { held: [] };
  const entry = { key: String(params.key), sig: JSON.stringify(commands), data: params.data ?? null, commands, hold, epoch };
  return withDebugger(tab.id, (target, session) => applyHold(target, session, entry));
}

async function dropHolds(tabId) {
  debuggerSessions.get(tabId)?.holds.clear();
  await detachDebugger(tabId);
}

function headerValue(headers, lowerName) {
  if (!headers || typeof headers !== 'object') return undefined;
  const key = Object.keys(headers).find((name) => name.toLowerCase() === lowerName);
  return key ? headers[key] : undefined;
}

// Where in the URL a part of a glob can end, lowest first, given where what comes before it can end. No place is
// kept twice and none is tried again, which a regular expression of many asterisks does.
function globEnds(part, ends, url) {
  if (!part.startsWith('*')) return ends.filter((end) => url.startsWith(part, end)).map((end) => end + part.length);
  const next = new Set();
  for (const start of part === '**' ? [ends[0]] : ends) {
    // An earlier start already reached this one, and with it every end this one can reach.
    if (next.has(start)) continue;
    const slash = part === '*' ? url.indexOf('/', start) : -1;
    for (let end = start; end <= (slash < 0 ? url.length : slash); end += 1) next.add(end);
  }
  return [...next];
}

// The URL rule of Wait For Response: a part of the URL, or with an asterisk a glob over all of it (* stops at /).
function urlFits(pattern, url) {
  if (!pattern.includes('*')) return url.includes(pattern);
  let ends = [0];
  for (const part of pattern.split(/(\*\*|\*)/)) {
    ends = globEnds(part, ends, url);
    if (!ends.length) return false;
  }
  return ends.includes(url.length);
}

const TEXT_MEDIA_TYPES = ['text/', 'json', 'xml', 'javascript', 'x-www-form-urlencoded'];

function pausedHeader(headers, lowerName) {
  const header = Array.isArray(headers)
    ? headers.find((item) => String(item.name).toLowerCase() === lowerName)
    : null;
  return header?.value === undefined ? '' : String(header.value);
}

function pausedBodyEligible(params) {
  const status = params.responseStatusCode;
  const method = String(params.request?.method || '').toUpperCase();
  if (typeof status !== 'number' || method === 'HEAD' || status === 204 || status === 205 || status === 304) {
    return false;
  }
  const headers = params.responseHeaders;
  if (status >= 300 && status < 400 && pausedHeader(headers, 'location')) return false;
  if (pausedHeader(headers, 'transfer-encoding').toLowerCase().includes('chunked')) return false;
  // Require a finite declared Content-Length within the capture limit so open streams (e.g. NDJSON/SSE) are
  // never held at the response stage waiting for EOF.
  const rawLength = pausedHeader(headers, 'content-length').trim();
  if (!/^\d+$/.test(rawLength)) return false;
  const declared = Number(rawLength);
  if (!Number.isSafeInteger(declared) || declared === 0 || declared > MAX_NETWORK_BODY_BYTES) return false;
  const mediaType = pausedHeader(headers, 'content-type').split(';')[0].trim().toLowerCase();
  if (mediaType.includes('text/event-stream')) return false;
  return !mediaType || TEXT_MEDIA_TYPES.some((kind) => mediaType.includes(kind));
}

async function rememberPausedBody(source, params) {
  const network = tabStates.get(source.tabId)?.network;
  if (!network || !params.networkId || !network.requests.has(params.networkId) || !pausedBodyEligible(params)) return;
  try {
    const result = await cdpSend(source, 'Fetch.getResponseBody', { requestId: params.requestId });
    if (!result || typeof result.body !== 'string') return;
    if (bodyBytes(result.body, result.base64Encoded) > MAX_NETWORK_BODY_BYTES) return;
    network.capturedBodies.set(params.networkId, result);
    if (network.capturedBodies.size > MAX_NETWORK_EVENTS) {
      network.capturedBodies.delete(network.capturedBodies.keys().next().value);
    }
  } catch {
    // Chrome keeps no body for some responses; leave the later wait to report it.
  }
}

async function answerResponsePaused(source, params) {
  try {
    await rememberPausedBody(source, params);
  } finally {
    await cdpSend(source, 'Fetch.continueResponse', { requestId: params.requestId })
      .catch(() => cdpSend(source, 'Fetch.continueRequest', { requestId: params.requestId }).catch(() => {}));
  }
}

// A request that fits a mock gets the run's answer, with the headers that let a page of another origin read it.
// The preflight of such a request is allowed what it asks for, so the request itself is sent and gets the mock.
async function answerPaused(source, params) {
  const { requestId, request, resourceType } = params;
  if ('responseStatusCode' in params || 'responseErrorReason' in params) {
    await answerResponsePaused(source, params);
    return;
  }
  const mocks = debuggerSessions.get(source.tabId)?.holds.get('mocks')?.data || [];
  const mock = mocks.find((candidate) => urlFits(candidate.url, request.url));
  if (!mock) {
    cdpSend(source, 'Fetch.continueRequest', { requestId }).catch(() => {});
    return;
  }
  const origin = headerValue(request.headers, 'origin');
  const asked = headerValue(request.headers, 'access-control-request-method');
  const headers = headerValue(request.headers, 'access-control-request-headers') || '';
  const cors = origin
    ? [{ name: 'Access-Control-Allow-Origin', value: origin }, { name: 'Access-Control-Allow-Credentials', value: 'true' }]
    : [];
  const answer = request.method === 'OPTIONS' && asked
    ? { responseCode: 204, responseHeaders: [...cors, { name: 'Access-Control-Allow-Methods', value: asked }, { name: 'Access-Control-Allow-Headers', value: headers }] }
    : { responseCode: mock.status, responseHeaders: [...mock.headers, ...cors], body: mock.body };
  const fulfill = (phrase) => cdpSend(source, 'Fetch.fulfillRequest', { requestId, ...answer, ...phrase });
  // Chrome refuses a status it has no phrase for, unless the answer brings one; fail the request rather than hang if both fail.
  fulfill()
    .catch(() => fulfill({ responsePhrase: 'Unknown' }))
    .catch((error) => {
      console.warn(`Optics mock fulfillment failed for ${request.url}: ${chromeErrorText(error)}`);
      return cdpSend(source, 'Fetch.failRequest', { requestId, errorReason: 'Failed' }).catch(() => {});
    });
}

async function networkArm(params) {
  const tab = await resolveTab(params, { checkOrigin: false });
  return armNetwork(tab.id, params);
}

async function enableNetworkDomains(session, buffers) {
  if (session.networkEnabled) return;
  await cdpSend(session.target, 'Network.enable', {
    maxResourceBufferSize: positiveInt(buffers.maxResourceBufferSize),
    maxTotalBufferSize: positiveInt(buffers.maxTotalBufferSize),
  });
  await cdpSend(session.target, 'Performance.enable');
  session.networkEnabled = true;
}

function assertArmLive(session, epoch, state = null, capture = null) {
  const intact = !capture || state?.network === capture;
  if (!controlLive(epoch) || !session.networkPinned || !intact) failPaused();
}

function ownsCapture(tabId, session, capture) {
  return debuggerSessions.get(tabId) === session && (!capture || tabStates.get(tabId)?.network === capture);
}

// From now on the tab keeps its fetch and XHR events; the cut-off is Chrome's clock, which their timestamps share,
// so the run can tell a request that began before the arm from one that began after it.
async function armNetwork(tabId, buffers) {
  const epoch = controlEpoch;
  const session = await attachDebuggerSession(tabId);
  if (!controlLive(epoch)) failPaused();
  session.networkPinned = true;
  clearTimeout(session.idleTimer);
  let capture = null;
  try {
    await enableNetworkDomains(session, buffers);
    await syncFetch(session);
    assertArmLive(session, epoch);
    const state = tabState(tabId);
    // The cursor is read before Chrome's clock: a request that starts while the clock is read keeps its place.
    const nextSeq = state.network?.nextSeq ?? 0;
    capture = {
      events: [], requests: new Set(), allowedIds: new Set(), nextSeq, allowedOrigins: buffers.allowedOrigins,
      received: new Map(), declared: new Map(), pendingBodies: new Set(), capturedBodies: new Map(),
    };
    state.network = capture;
    const { metrics } = await cdpSend(session.target, 'Performance.getMetrics');
    assertArmLive(session, epoch, state, capture);
    const cutoff = metrics.find((metric) => metric.name === 'Timestamp')?.value;
    return { cutoff, nextSeq };
  } catch (error) {
    if (ownsCapture(tabId, session, capture)) await disarmNetwork(tabId);
    throw error;
  }
}

function positiveInt(value) {
  return Number.isInteger(value) && value > 0 ? value : undefined;
}

async function disarmNetwork(tabId) {
  const state = tabStates.get(tabId);
  if (state) state.network = null;
  const session = debuggerSessions.get(tabId);
  if (!session) return;
  const hadNetwork = session.networkPinned || session.networkEnabled;
  if (!hadNetwork) return;
  session.networkPinned = false;
  if (session.networkEnabled) {
    session.networkEnabled = false;
    // Set Network offline holds the Network domain open; only disable Network when no hold needs it.
    if (!session.holds.has('network')) await cdpSend(session.target, 'Network.disable').catch(() => {});
    await cdpSend(session.target, 'Performance.disable').catch(() => {});
  }
  await syncFetch(session, { bestEffort: true });
  touchDebugger(session);
}

function admitRequest(network, params) {
  if (!NETWORK_TYPES.has(params.type) || !originInList(params.documentURL, network.allowedOrigins)) return;
  network.requests.add(params.requestId);
  network.allowedIds.add(params.requestId);
  if (network.allowedIds.size > MAX_NETWORK_EVENTS) network.allowedIds.delete(network.allowedIds.values().next().value);
}

function keepNetworkEvent(tabId, method, params) {
  const network = tabStates.get(tabId)?.network;
  if (!network) return;
  // With allowed_origins, a request counts only when the page or frame that sent it is on the list: a tab that leaves
  // the list keeps none of what it sends there.
  if (method === 'Network.requestWillBeSent') {
    admitRequest(network, params);
    network.received.delete(params.requestId);
    network.declared.delete(params.requestId);
    network.capturedBodies.delete(params.requestId);
  }
  if (!network.requests.has(params.requestId)) return;
  if (method === 'Network.responseReceived') network.declared.set(params.requestId, declaredBytes(params.response?.headers));
  if (method === 'Network.dataReceived') {
    const received = Number(params.dataLength);
    if (Number.isFinite(received) && received > 0) {
      network.received.set(params.requestId, (network.received.get(params.requestId) || 0) + received);
    }
  }
  const event = { seq: network.nextSeq, method, params: networkParams(method, params) };
  if (method === 'Network.loadingFinished') {
    const bodyState = { done: false, value: null };
    event.bodyState = bodyState;
    const captured = network.capturedBodies.get(params.requestId);
    network.capturedBodies.delete(params.requestId);
    if (captured) {
      bodyState.value = captured;
      bodyState.done = true;
    } else {
      const pending = keepResponseBody(network, tabId, params);
      if (pending) {
        network.pendingBodies.add(pending);
        pending.then((body) => {
          bodyState.value = body;
          bodyState.done = true;
        }).finally(() => network.pendingBodies.delete(pending));
      } else {
        bodyState.done = true;
      }
    }
  }
  network.events.push(event);
  network.nextSeq += 1;
  if (network.events.length > MAX_NETWORK_EVENTS) network.events.shift();
  if (method === 'Network.loadingFinished' || method === 'Network.loadingFailed') {
    network.requests.delete(params.requestId);
    network.received.delete(params.requestId);
    network.declared.delete(params.requestId);
    network.capturedBodies.delete(params.requestId);
  }
}

function declaredBytes(headers) {
  if (!headers || typeof headers !== 'object') return undefined;
  const name = Object.keys(headers).find((key) => key.toLowerCase() === 'content-length');
  const value = name === undefined ? undefined : Number(headers[name]);
  return Number.isFinite(value) && value >= 0 ? value : undefined;
}

function bodyBytes(body, base64Encoded) {
  if (base64Encoded) {
    const padding = body.endsWith('==') ? 2 : body.endsWith('=') ? 1 : 0;
    return Math.max(0, Math.floor((body.length * 3) / 4) - padding);
  }
  return new TextEncoder().encode(body).length;
}

// Capture a fetch/XHR body while Chrome still holds it: navigation can evict it before a wait reads it.
function keepResponseBody(network, tabId, params) {
  const requestId = params.requestId;
  const received = network.received.get(requestId) || 0;
  const declared = network.declared.get(requestId);
  if (received > MAX_NETWORK_BODY_BYTES || (declared !== undefined && declared > MAX_NETWORK_BODY_BYTES)) {
    return null;
  }
  const session = debuggerSessions.get(tabId);
  if (!session?.networkEnabled) return null;
  return cdpSend(session.target, 'Network.getResponseBody', { requestId })
    .then((result) => {
      if (!result || typeof result.body !== 'string') return null;
      return bodyBytes(result.body, result.base64Encoded) > MAX_NETWORK_BODY_BYTES ? null : result;
    })
    .catch(() => null);
}

// Only what the run reads of each event: a request's initiator stack or post data can be large.
function networkParams(method, params) {
  const { requestId } = params;
  if (method === 'Network.requestWillBeSent') {
    const request = { method: params.request?.method, url: params.request?.url };
    return { requestId, timestamp: params.timestamp, type: params.type, request, redirectResponse: responseBrief(params.redirectResponse) };
  }
  if (method === 'Network.responseReceived') return { requestId, response: responseBrief(params.response) };
  if (method === 'Network.dataReceived') return { requestId, dataLength: params.dataLength };
  return { requestId, errorText: params.errorText, canceled: params.canceled };
}

function responseBrief(response) {
  return response ? { url: response.url, status: response.status, headers: response.headers } : undefined;
}

function serializedBytes(value) {
  return new TextEncoder().encode(JSON.stringify(value)).length;
}

async function networkTake(params) {
  const tab = await resolveTab(params);
  const network = tabStates.get(tab.id)?.network;
  if (!network) return { events: [], nextSeq: Number(params.sinceSeq) || 0, pending: false, more: false };
  const since = Number(params.sinceSeq) || 0;
  network.events = network.events.filter((event) => event.seq >= since);
  const snapshot = network.events.slice();
  const cursor = network.nextSeq;
  const events = [];
  let bytes = 32;
  let nextSeq = since;
  let pending = false;
  let index = 0;
  for (; index < snapshot.length; index += 1) {
    const event = snapshot[index];
    if (event.bodyState && !event.bodyState.done) {
      pending = true;
      break;
    }
    const kept = { method: event.method, params: event.params };
    if (event.bodyState?.value) {
      const body = event.bodyState.value;
      kept.params = { ...event.params, body: body.body, base64Encoded: Boolean(body.base64Encoded) };
    }
    const size = serializedBytes(kept) + 1;
    if (events.length && bytes + size > MAX_NETWORK_TAKE_BYTES) break;
    events.push(kept);
    bytes += size;
    nextSeq = event.seq + 1;
  }
  if (!snapshot.length) return { events, nextSeq: cursor, pending: false, more: false };
  return { events, nextSeq, pending, more: !pending && index < snapshot.length };
}

async function networkBody(params) {
  const tab = await resolveTab(params);
  const network = tabStates.get(tab.id)?.network;
  const session = debuggerSessions.get(tab.id);
  const requestId = String(params.requestId);
  if (!network || !session?.networkEnabled) return { body: null };
  if (network.allowedOrigins?.length && !network.allowedIds.has(requestId)) return { body: null };
  try {
    await session.ready;
    const { body, base64Encoded } = await cdpSend(session.target, 'Network.getResponseBody', { requestId });
    return { body, base64Encoded };
  } catch {
    // Chrome evicts old bodies and keeps none for some responses.
    return { body: null };
  }
}

function mouse(target, type, x, y, extra = {}) {
  return cdpSend(target, 'Input.dispatchMouseEvent', { type, x, y, ...extra });
}

async function clickAt(tabId, params, { x, y, repeat }) {
  const button = params.button || 'left';
  await throwIfDialogPending(tabId);
  await steadyViewport(tabId);
  await sendControl({ tabId, allFrames: true }, openActionWindow(tabId));
  return runPageAction(tabId, 0, params, () => withDebugger(tabId, async (target) => {
    await mouse(target, 'mouseMoved', x, y, { button: 'none' });
    for (let clickCount = 1; clickCount <= repeat; clickCount += 1) {
      await mouse(target, 'mousePressed', x, y, { button, clickCount }); // NOSONAR: pointer events must reach the page in order.
      await mouse(target, 'mouseReleased', x, y, { button, clickCount }); // NOSONAR: pointer events must reach the page in order.
    }
    return { clicked: true, x, y };
  }));
}

async function cdpClick(params) {
  const tab = await resolveTab(params);
  const point = { x: requireNumber(params, 'x'), y: requireNumber(params, 'y'), repeat: repeatOf(params, 'clickCount') };
  return clickAt(tab.id, params, point);
}

async function cdpWheel(params) {
  const tab = await resolveTab(params);
  const [x, y, dx, dy] = ['x', 'y', 'dx', 'dy'].map((name) => requireNumber(params, name));
  await throwIfDialogPending(tab.id);
  await steadyViewport(tab.id);
  await withDebugger(tab.id, async (target) => {
    await mouse(target, 'mouseMoved', x, y, { button: 'none' });
    await mouse(target, 'mouseWheel', x, y, { deltaX: dx, deltaY: dy });
  });
  return { scrolled: true, x, y, dx, dy };
}

async function cdpLongPress(params) {
  const tab = await resolveTab(params);
  const [x, y] = ['x', 'y'].map((name) => requireNumber(params, name));
  const holdMs = Math.round(clampNumber(params.holdMs, 1000, 0, 30000));
  await throwIfDialogPending(tab.id);
  await steadyViewport(tab.id);
  await sendControl({ tabId: tab.id, allFrames: true }, openActionWindow(tab.id));
  return runPageAction(tab.id, 0, params, () => withDebugger(tab.id, async (target) => {
    await mouse(target, 'mouseMoved', x, y, { button: 'none' });
    await mouse(target, 'mousePressed', x, y, { button: 'left', buttons: 1, clickCount: 1 });
    try {
      await delay(holdMs);
    } finally {
      await mouse(target, 'mouseReleased', x, y, { button: 'left', buttons: 0, clickCount: 1 }).catch(() => {});
    }
    return { pressed: true, x, y, holdMs };
  }));
}

async function cdpDrag(params) {
  const tab = await resolveTab(params);
  const [x1, y1, x2, y2] = ['x1', 'y1', 'x2', 'y2'].map((name) => requireNumber(params, name));
  const steps = Math.round(clampNumber(params.steps, 10, 2, 30));
  await throwIfDialogPending(tab.id);
  await steadyViewport(tab.id);
  await sendControl({ tabId: tab.id, allFrames: true }, openActionWindow(tab.id));
  return runPageAction(tab.id, 0, params, () => withDebugger(tab.id, async (target) => {
    await mouse(target, 'mouseMoved', x1, y1, { button: 'none' });
    await mouse(target, 'mousePressed', x1, y1, { button: 'left', buttons: 1, clickCount: 1 });
    let lastX = x1;
    let lastY = y1;
    try {
      for (let i = 1; i <= steps; i += 1) {
        lastX = Math.round(x1 + ((x2 - x1) * i) / steps);
        lastY = Math.round(y1 + ((y2 - y1) * i) / steps);
        await mouse(target, 'mouseMoved', lastX, lastY, { button: 'left', buttons: 1 }); // NOSONAR: each move depends on the pointer's last position.
      }
    } finally {
      await mouse(target, 'mouseReleased', lastX, lastY, { button: 'left', buttons: 0, clickCount: 1 }).catch(() => {});
    }
    return { dragged: true };
  }));
}

const MODIFIER_KEYS = {
  Alt: { key: 'Alt', code: 'AltLeft', vk: 18, bit: 1 },
  Control: { key: 'Control', code: 'ControlLeft', vk: 17, bit: 2 },
  Meta: { key: 'Meta', code: 'MetaLeft', vk: 91, bit: 4 },
  Shift: { key: 'Shift', code: 'ShiftLeft', vk: 16, bit: 8 },
};
const MODIFIER_ALIASES = { alt: 'Alt', option: 'Alt', ctrl: 'Control', control: 'Control', meta: 'Meta', cmd: 'Meta', command: 'Meta', shift: 'Shift' };

const NAMED_KEYS = {
  space: [' ', 'Space', ' ', 32],
  spacebar: [' ', 'Space', ' ', 32],
  enter: ['Enter', 'Enter', '\r', 13],
  return: ['Enter', 'Enter', '\r', 13],
  tab: ['Tab', 'Tab', '', 9],
  escape: ['Escape', 'Escape', '', 27],
  esc: ['Escape', 'Escape', '', 27],
  backspace: ['Backspace', 'Backspace', '', 8],
  delete: ['Delete', 'Delete', '', 46],
  del: ['Delete', 'Delete', '', 46],
  insert: ['Insert', 'Insert', '', 45],
  home: ['Home', 'Home', '', 36],
  end: ['End', 'End', '', 35],
  pageup: ['PageUp', 'PageUp', '', 33],
  page_up: ['PageUp', 'PageUp', '', 33],
  pagedown: ['PageDown', 'PageDown', '', 34],
  page_down: ['PageDown', 'PageDown', '', 34],
  arrowleft: ['ArrowLeft', 'ArrowLeft', '', 37],
  left: ['ArrowLeft', 'ArrowLeft', '', 37],
  arrowup: ['ArrowUp', 'ArrowUp', '', 38],
  up: ['ArrowUp', 'ArrowUp', '', 38],
  arrowright: ['ArrowRight', 'ArrowRight', '', 39],
  right: ['ArrowRight', 'ArrowRight', '', 39],
  arrowdown: ['ArrowDown', 'ArrowDown', '', 40],
  down: ['ArrowDown', 'ArrowDown', '', 40],
};

// On macOS, Cmd shortcuts are editing commands, not key events, so CDP needs
// them named explicitly (as Puppeteer does).
const MAC_COMMANDS = { KeyA: 'selectAll', KeyC: 'copy', KeyX: 'cut', KeyV: 'paste', KeyZ: 'undo' };

function singleCharKey(raw) {
  const upper = raw.toUpperCase();
  if (/^[A-Z]$/.test(upper)) return [raw, `Key${upper}`, raw, upper.codePointAt(0)];
  if (/^\d$/.test(raw)) return [raw, `Digit${raw}`, raw, raw.codePointAt(0)];
  return [raw, raw, raw, 0];
}

function resolveKeyParts(raw) {
  if (raw === ' ') return NAMED_KEYS.space;
  const alias = raw.toLowerCase().trim();
  if (NAMED_KEYS[alias]) return NAMED_KEYS[alias];
  if ([...raw].length === 1 && raw >= ' ' && raw !== '\u007f') return singleCharKey(raw);
  const fMatch = /^f([1-9]|1[0-2])$/.exec(alias);
  if (fMatch) return [`F${fMatch[1]}`, `F${fMatch[1]}`, '', 111 + Number(fMatch[1])];
  return [raw, raw, '', 0];
}

function keyEvent(key, code, vk, modifiers) {
  const event = { key, code, modifiers };
  if (vk) {
    event.windowsVirtualKeyCode = vk;
    event.nativeVirtualKeyCode = vk;
  }
  return event;
}

function macCommand(code, modifiers) {
  if (navigator.userAgentData?.platform !== 'macOS' || (modifiers & ~MODIFIER_KEYS.Shift.bit) !== MODIFIER_KEYS.Meta.bit) return null;
  if (code === 'KeyZ' && modifiers & MODIFIER_KEYS.Shift.bit) return 'redo';
  return modifiers & MODIFIER_KEYS.Shift.bit ? null : MAC_COMMANDS[code] || null;
}

function shiftedParts(parts, modifiers) {
  const [key, code, text, vk] = parts;
  if (!(modifiers & MODIFIER_KEYS.Shift.bit) || !/^[a-z]$/.test(key)) return parts;
  return [key.toUpperCase(), code, text.toUpperCase(), vk];
}

function keyDescriptor(rawKey, modifiers) {
  const [key, code, baseText, vk] = shiftedParts(resolveKeyParts(String(rawKey)), modifiers);
  const suppressText = Boolean(modifiers & (MODIFIER_KEYS.Control.bit | MODIFIER_KEYS.Meta.bit | MODIFIER_KEYS.Alt.bit));
  const text = suppressText ? '' : baseText;
  const event = keyEvent(key, code, vk, modifiers);
  const command = macCommand(code, modifiers);
  if (command) event.commands = [command];
  return { event, text, key };
}

function modifierList(params) {
  const names = Array.isArray(params.modifierKeys) ? params.modifierKeys : [];
  return names.map((name) => {
    const canonical = MODIFIER_KEYS[name] ? name : MODIFIER_ALIASES[String(name).toLowerCase()];
    if (!canonical) fail('bad_params', `Unknown modifier key: ${name}`);
    return MODIFIER_KEYS[canonical];
  });
}

async function pressKey(target, desc) {
  const type = desc.text ? 'keyDown' : 'rawKeyDown';
  await cdpSend(target, 'Input.dispatchKeyEvent', { ...desc.event, type, text: desc.text, unmodifiedText: desc.text });
  await cdpSend(target, 'Input.dispatchKeyEvent', { ...desc.event, type: 'keyUp' });
}

async function pressChord(target, rawKey, modifiers) {
  let bits = 0;
  for (const mod of modifiers) {
    bits |= mod.bit;
    await cdpSend(target, 'Input.dispatchKeyEvent', { ...keyEvent(mod.key, mod.code, mod.vk, bits), type: 'rawKeyDown' }); // NOSONAR: modifier keys must go down in order.
  }
  const desc = keyDescriptor(rawKey, bits);
  await pressKey(target, desc);
  for (const mod of [...modifiers].reverse()) {
    bits &= ~mod.bit;
    await cdpSend(target, 'Input.dispatchKeyEvent', { ...keyEvent(mod.key, mod.code, mod.vk, bits), type: 'keyUp' }); // NOSONAR: modifier keys must go up in order.
  }
  return desc.key;
}

async function cdpKey(params) {
  const tab = await resolveTab(params);
  if (typeof params.key !== 'string' || !params.key) fail('bad_params', 'key must be a non-empty string');
  const modifiers = modifierList(params);
  await throwIfDialogPending(tab.id);
  await sendControl({ tabId: tab.id, allFrames: true }, openActionWindow(tab.id));
  return runPageAction(tab.id, 0, params, () => withDebugger(tab.id, async (target) => {
    const pressed = await pressChord(target, params.key, modifiers);
    return { pressed, modifierKeys: modifiers.map((mod) => mod.key) };
  }));
}

const KEY_FOR_CHAR = { '\n': 'Enter', '\r': 'Enter', '\t': 'Tab' };

async function typeCharacter(target, ch) {
  const named = KEY_FOR_CHAR[ch];
  if (!named && !(ch >= ' ' && ch <= '~')) return cdpSend(target, 'Input.insertText', { text: ch });
  return pressKey(target, keyDescriptor(named || ch, 0));
}

async function cdpType(params) {
  const tab = await resolveTab(params);
  const text = String(params.text ?? '');
  await throwIfDialogPending(tab.id);
  await sendControl({ tabId: tab.id, allFrames: true }, openActionWindow(tab.id));
  let watch = null;
  let typing = null;
  const result = await runPageAction(tab.id, 0, params, (navigation) => {
    watch = navigation;
    typing = withDebugger(tab.id, async (target) => {
      for (const ch of text) {
        // A navigation under way may replace the page before the extension hears of it, so no key goes out meanwhile.
        if (watch.pending) await waitAtMost(watch.pending, params.deadline - Date.now());
        // A new document ends the step for its caller, so the keys left would go to that page.
        if (watch.gone) break;
        // The caller already has its timeout: a key sent after it would type into whatever the run does next.
        if (Date.now() >= params.deadline) fail('timeout', `cdp.type stopped at its ${params.timeoutMs} ms limit`);
        await typeCharacter(target, ch); // NOSONAR: characters must be typed in order.
      }
      return { typed: true, length: [...text].length };
    });
    return typing;
  });
  // Only the key in flight is left, and a dialog of the new page can hold it.
  if (watch.gone) await waitAtMost(typing.catch(() => {}), DIALOG_ACTION_GRACE_MS);
  return result;
}

// A cross-origin iframe runs in its own process with its own debugger session,
// and Chrome reports a file chooser on the session of the frame that opened it.
async function frameSessions(tabId, target) {
  const sessions = [target];
  const onAttached = (source, method, event) => {
    if (source.tabId === tabId && method === 'Target.attachedToTarget' && event.targetInfo.type === 'iframe') {
      sessions.push({ tabId, sessionId: event.sessionId });
    }
  };
  chrome.debugger.onEvent.addListener(onAttached);
  try {
    let index = 0;
    while (index < sessions.length) {
      await cdpSend(sessions[index], 'Target.setAutoAttach', { autoAttach: true, waitForDebuggerOnStart: false, flatten: true }).catch(() => {}); // NOSONAR: the queue grows as frames attach, so each is armed before the next.
      index += 1;
    }
  } finally {
    chrome.debugger.onEvent.removeListener(onAttached);
  }
  return sessions;
}

async function releaseFileChoosers(sessions, pageWasEnabled) {
  await Promise.all(sessions.map((session) => cdpSend(session, 'Page.setInterceptFileChooserDialog', { enabled: false }).catch(() => {})));
  if (!pageWasEnabled) await cdpSend(sessions[0], 'Page.disable').catch(() => {});
  await cdpSend(sessions[0], 'Target.setAutoAttach', { autoAttach: false, waitForDebuggerOnStart: false, flatten: true }).catch(() => {});
}

function uploadFilesOf(params) {
  const files = params.files;
  if (!Array.isArray(files) || !files.length || files.some((file) => typeof file !== 'string' || !file)) {
    fail('bad_params', 'files must be a non-empty list of file paths');
  }
  return files;
}

// Presses the point with the file chooser intercepted and gives the files to
// the field Chrome names, so the native dialog never shows.
async function cdpUploadFiles(params) {
  const tab = await resolveTab(params);
  const [x, y] = ['x', 'y'].map((name) => requireNumber(params, name));
  const files = uploadFilesOf(params);
  const waitMs = clampNumber(params.chooserWaitMs, FILE_CHOOSER_WAIT_MS, 250, 60000);
  await sendControl({ tabId: tab.id, allFrames: true }, openActionWindow(tab.id));
  let given = 0;
  const tail = await runPageAction(tab.id, 0, params, (watch) => withDebugger(tab.id, async (target, session) => {
    const sessions = await frameSessions(tab.id, target);
    let opened;
    const chooser = new Promise((resolve) => { opened = resolve; });
    const onChooser = (source, method, event) => {
      if (source.tabId === tab.id && method === 'Page.fileChooserOpened') opened({ source, mode: event.mode, backendNodeId: event.backendNodeId });
    };
    chrome.debugger.onEvent.addListener(onChooser);
    try {
      await Promise.all(sessions.map((frameSession) => {
        const armed = cdpSend(frameSession, 'Page.enable').then(() => cdpSend(frameSession, 'Page.setInterceptFileChooserDialog', { enabled: true }));
        // A frame that left the page opens no chooser.
        return frameSession === target ? armed : armed.catch(() => {});
      }));
      await mouse(target, 'mouseMoved', x, y, { button: 'none' });
      await mouse(target, 'mousePressed', x, y, { button: 'left', clickCount: 1 });
      await mouse(target, 'mouseReleased', x, y, { button: 'left', clickCount: 1 });
      // A press that leaves the page opens no chooser there, so the wait ends with the page.
      const field = await Promise.race([chooser, delay(waitMs), watch.end]);
      if (!field) fail('no_file_chooser', 'The press opened no file chooser');
      if (field.mode !== 'selectMultiple' && files.length > 1) fail('one_file_field', `The file field takes one file, not ${files.length}`);
      await cdpSend(field.source, 'DOM.setFileInputFiles', { files, backendNodeId: field.backendNodeId });
      given = files.length;
      return { uploaded: given };
    } finally {
      chrome.debugger.onEvent.removeListener(onChooser);
      await releaseFileChoosers(sessions, session.pageEnabled);
    }
  }));
  // The field's own change handler can leave the page before the action returns.
  return given ? { ...tail, uploaded: given } : tail;
}

async function popupStatus() {
  const id = await ensureIdentity();
  return {
    connected: Boolean(port && brokerMeta.connected),
    browserName: brokerMeta.browserName,
    isDefault: brokerMeta.isDefault,
    instanceId: id.instanceId,
    label: profileLabel,
    profileEmail: await profileEmail(),
    controlEnabled,
  };
}

const DIALOG_TYPES = new Set(['alert', 'confirm', 'prompt']);

function parseDialogEntry(entry) {
  if (!entry || typeof entry.at !== 'number') return null;
  if (entry.phase === 'blocked') return { phase: 'blocked', url: String(entry.url || '').slice(0, 2000) };
  if (!DIALOG_TYPES.has(entry.type) || !['opening', 'closed', 'auto'].includes(entry.phase)) return null;
  return { phase: entry.phase, type: entry.type, message: String(entry.message ?? '').slice(0, 2000), at: entry.at, accepted: Boolean(entry.accepted) };
}

function handleDialogPageEvent(tabId, frameId, entry) {
  const state = tabState(tabId);
  if (entry.phase === 'blocked') {
    pushNotice(tabId, { kind: 'popupBlocked', url: entry.url });
    return;
  }
  state.lastDialogMessage = entry.message;
  if (entry.phase === 'opening') {
    if (state.policy && debuggerSessions.get(tabId)?.pageEnabled) return;
    state.openDialog = { ...entry, frameId };
    for (const waiter of state.dialogWaiters) waiter(state.openDialog);
    state.dialogWaiters.clear();
    return;
  }
  if (state.openDialog?.at === entry.at) state.openDialog = null;
  pushNotice(tabId, { kind: 'dialog', type: entry.type, message: entry.message, accepted: entry.accepted });
}

// Tabs Optics never touched keep no state, so the user's own browsing is not
// recorded.
function handlePageEvent(message, sender) {
  const tabId = sender.tab?.id;
  const state = tabStates.get(tabId);
  if (!state) return;
  if (message.kind === 'log') {
    recordLog(state, message.entry);
    return;
  }
  const entry = message.kind === 'dialog' ? parseDialogEntry(message.entry) : null;
  if (entry) handleDialogPageEvent(tabId, sender.frameId || 0, entry);
}

const RUNTIME_MESSAGE_HANDLERS = {
  'opticsBridge.pageEvent': {
    from: 'page',
    handle: (message, sender) => {
      handlePageEvent(message, sender);
      return false;
    },
  },
  'opticsBridge.popup.getStatus': {
    from: 'popup',
    handle: (_message, _sender, sendResponse) => {
      if (!port) connectNow();
      void popupStatus().then(sendResponse);
      return true;
    },
  },
  'opticsBridge.popup.setLabel': {
    from: 'popup',
    handle: (message, _sender, sendResponse) => {
      void setLabel(message.label).then(popupStatus).then(sendResponse);
      return true;
    },
  },
  'opticsBridge.popup.setControl': {
    from: 'popup',
    handle: (message, _sender, sendResponse) => {
      void setControl(message.enabled).then(popupStatus).then(sendResponse);
      return true;
    },
  },
  'opticsBridge.popup.makeDefault': {
    from: 'popup',
    handle: (_message, _sender, sendResponse) => {
      if (port) {
        port.postMessage({ type: 'profile.makeDefault', instanceId });
        brokerMeta.isDefault = true;
      }
      void popupStatus().then(sendResponse);
      return true;
    },
  },
};

function trustedSender(kind, sender) {
  if (sender.id !== chrome.runtime.id) return false;
  return kind === 'page' ? sender.tab?.id !== undefined : !sender.tab;
}

function onRuntimeMessage(message, sender, sendResponse) {
  const route = RUNTIME_MESSAGE_HANDLERS[message?.type];
  if (!route || !trustedSender(route.from, sender)) return false;
  return route.handle(message, sender, sendResponse);
}

// A tab that a run drives, or a popup of one that the run has not taken yet.
function isDriven(tabId) {
  const state = tabStates.get(tabId);
  return Boolean(state) && (state.owned || (popupsSeen.has(tabId) && isDriven(state.openerTabId)));
}

function notePopup(openerTabId, tabId, url) {
  if (popupsSeen.has(tabId) || !isDriven(openerTabId)) return;
  popupsSeen.add(tabId);
  const opener = tabState(openerTabId);
  tabState(tabId).openerTabId = openerTabId;
  pushNotice(openerTabId, { kind: 'popup', tabId, openerTabId, url: url || '' });
  if (opener.policy) applyPolicy(tabId, opener.policy).catch(() => {});
}

function onTabCreated(tab) {
  if (tab.openerTabId === undefined || tab.openerTabId === null) return;
  notePopup(tab.openerTabId, tab.id, tab.pendingUrl || tab.url);
}

// Also covers noopener popups, which carry no openerTabId.
function onCreatedNavigationTarget(details) {
  notePopup(details.sourceTabId, details.tabId, details.url);
}

async function hookExistingTabs() {
  const tabs = await chrome.tabs.query({});
  await Promise.allSettled(tabs.filter((t) => /^(https?|file):/i.test(t.url || '') && !t.discarded).map(async (t) => {
    const target = { tabId: t.id, allFrames: true };
    await chrome.scripting.executeScript({ target, files: [PAGE_HOOK_FILE], world: 'MAIN' });
    await chrome.scripting.executeScript({ target, files: [DIALOG_RELAY_FILE] });
  }));
}

chrome.debugger.onDetach.addListener(onDebuggerDetach);
chrome.debugger.onEvent.addListener(onDebuggerEvent);
chrome.runtime.onMessage.addListener(onRuntimeMessage);
chrome.tabs.onRemoved.addListener(onTabRemoved);
chrome.tabs.onUpdated.addListener((tabId, changeInfo) => {
  if (changeInfo.status === 'loading') {
    const state = tabStates.get(tabId);
    if (state) state.openDialog = null;
  }
});
chrome.tabs.onCreated.addListener(onTabCreated);
chrome.webNavigation.onCreatedNavigationTarget.addListener(onCreatedNavigationTarget);
chrome.webNavigation.onCommitted.addListener(onNavigationCommitted);
chrome.runtime.onStartup.addListener(connectNow);
chrome.runtime.onInstalled.addListener(() => {
  connectNow();
  hookExistingTabs().catch(() => {});
});

refreshBadge();
connectNative();

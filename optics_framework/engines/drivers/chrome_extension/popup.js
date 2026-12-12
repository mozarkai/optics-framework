'use strict';

const dotEl = document.getElementById('dot');
const statusTextEl = document.getElementById('status-text');
const browserNameEl = document.getElementById('browser-name');
const instanceIdEl = document.getElementById('instance-id');
const profileEmailEl = document.getElementById('profile-email');
const labelPromptEl = document.getElementById('label-prompt');
const defaultBadgeEl = document.getElementById('default-badge');
const labelInput = document.getElementById('profile-label');
const allowControlInput = document.getElementById('allow-control');
const saveBtn = document.getElementById('save-label');
const makeDefaultBtn = document.getElementById('make-default');
const feedbackEl = document.getElementById('feedback');

function showFeedback(text, isError = false) {
  feedbackEl.textContent = text;
  feedbackEl.style.color = isError ? '#b91c1c' : '#0f766e';
  feedbackEl.hidden = false;
}

function connectionView(connected, paused) {
  if (paused) return ['paused', 'Paused'];
  return connected ? ['connected', 'Connected'] : ['disconnected', 'Waiting for Optics'];
}

function renderConnection(connected, state) {
  const [dotClass, label] = connectionView(connected, connected && state?.controlEnabled === false);
  dotEl.className = `dot ${dotClass}`;
  statusTextEl.textContent = label;
  browserNameEl.textContent = state?.browserName || 'Chromium';
  instanceIdEl.textContent = state?.instanceId ? state.instanceId.slice(0, 12) : '—';
  profileEmailEl.textContent = state?.profileEmail || 'Not signed in';
  allowControlInput.checked = state?.controlEnabled !== false;
}

function renderDefaultState(connected, isDefault) {
  defaultBadgeEl.textContent = isDefault ? 'Active default' : 'No';
  defaultBadgeEl.className = isDefault ? 'badge active' : 'badge';
  makeDefaultBtn.disabled = !connected || isDefault;
}

function render(state) {
  const connected = Boolean(state?.connected);
  renderConnection(connected, state);
  renderDefaultState(connected, Boolean(state?.isDefault));
  if (document.activeElement !== labelInput) {
    labelInput.value = state?.label || '';
  }
  labelPromptEl.hidden = Boolean(state?.profileEmail || state?.label);
}

async function refresh() {
  try {
    const state = await chrome.runtime.sendMessage({ type: 'opticsBridge.popup.getStatus' });
    render(state);
  } catch (error) {
    showFeedback(error.message || 'Unable to read status', true);
  }
}

saveBtn.addEventListener('click', async () => {
  try {
    const state = await chrome.runtime.sendMessage({
      type: 'opticsBridge.popup.setLabel',
      label: labelInput.value.trim(),
    });
    render(state);
    showFeedback('Profile label saved.');
  } catch (error) {
    showFeedback(error.message || 'Failed to save label', true);
  }
});

allowControlInput.addEventListener('change', async () => {
  try {
    const state = await chrome.runtime.sendMessage({
      type: 'opticsBridge.popup.setControl',
      enabled: allowControlInput.checked,
    });
    render(state);
    showFeedback(allowControlInput.checked ? 'Optics control enabled.' : 'Optics control paused for this profile.');
  } catch (error) {
    showFeedback(error.message || 'Failed to update control setting', true);
  }
});

makeDefaultBtn.addEventListener('click', async () => {
  try {
    const state = await chrome.runtime.sendMessage({ type: 'opticsBridge.popup.makeDefault' });
    render(state);
    showFeedback('This profile is now the default for Optics.');
  } catch (error) {
    showFeedback(error.message || 'Could not update default', true);
  }
});

void refresh(); // NOSONAR: popup.js is a classic script; top-level await is not available here.

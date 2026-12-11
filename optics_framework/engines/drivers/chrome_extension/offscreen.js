'use strict';

const area = document.getElementById('clipboard');

// execCommand copy/paste works in an offscreen document without window focus
// or a site permission prompt, unlike navigator.clipboard.
function clipboardOp(write, text) {
  area.value = write ? text : '';
  area.focus();
  area.select();
  try {
    if (!document.execCommand(write ? 'copy' : 'paste')) {
      return { error: `execCommand('${write ? 'copy' : 'paste'}') was refused` };
    }
    return write ? {} : { text: area.value };
  } finally {
    area.value = '';
  }
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (message?.type !== 'opticsBridge.offscreen.clipboard' || sender.id !== chrome.runtime.id) return;
  sendResponse(clipboardOp(Boolean(message.write), String(message.text ?? '')));
});

'use strict';

const area = document.getElementById('clipboard');

// execCommand copy/paste works in an offscreen document without window focus
// or a site permission prompt, unlike navigator.clipboard.
function clipboardOp(write, text) {
  area.value = write ? text : '';
  area.focus();
  area.select();
  // An empty selection copies nothing, so the copy event carries the text: empty text empties the clipboard.
  const allow = (event) => event.preventDefault();
  const carry = (event) => {
    event.clipboardData.setData('text/plain', text);
    event.preventDefault();
  };
  if (write) {
    document.addEventListener('beforecopy', allow);
    document.addEventListener('copy', carry);
  }
  try {
    if (!document.execCommand(write ? 'copy' : 'paste')) { // NOSONAR: the offscreen document needs execCommand for clipboard access without focus.
      return { error: `execCommand('${write ? 'copy' : 'paste'}') was refused` };
    }
    return write ? {} : { text: area.value };
  } finally {
    document.removeEventListener('beforecopy', allow);
    document.removeEventListener('copy', carry);
    area.value = '';
  }
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (message?.type !== 'opticsBridge.offscreen.clipboard' || sender.id !== chrome.runtime.id) return;
  sendResponse(clipboardOp(Boolean(message.write), String(message.text ?? '')));
});

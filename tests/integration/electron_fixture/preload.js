const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('fieldNotes', {
  list: () => ipcRenderer.invoke('notes:list'),
  get: (id) => ipcRenderer.invoke('notes:get', id),
  save: (note) => ipcRenderer.invoke('notes:save', note),
  remove: (id) => ipcRenderer.invoke('notes:delete', id),
  settings: () => ipcRenderer.invoke('settings:get'),
  setSettings: (value) => ipcRenderer.invoke('settings:set', value),
  openSettings: () => ipcRenderer.send('settings:open'),
  on: (channel, listener) => ipcRenderer.on(channel, (_e, value) => listener(value)),
});

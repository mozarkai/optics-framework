const { app, BrowserWindow, Menu, dialog, ipcMain } = require('electron');
const fs = require('node:fs');
const path = require('node:path');

const LOAD_DELAY_MS = 600;
let main;
let settings;

const storePath = () => path.join(app.getPath('userData'), 'store.json');

function readStore() {
  try {
    return JSON.parse(fs.readFileSync(storePath(), 'utf8'));
  } catch {
    return { notes: [], settings: { theme: 'light', confirmDelete: true }, nextId: 1 };
  }
}

function writeStore(store) {
  fs.writeFileSync(storePath(), JSON.stringify(store, null, 2));
}

function page(file, options) {
  const win = new BrowserWindow({
    width: 900, height: 640, show: true,
    webPreferences: { preload: path.join(__dirname, 'preload.js'), contextIsolation: true, sandbox: true },
    ...options,
  });
  win.loadFile(path.join(__dirname, file));
  return win;
}

function openSettings() {
  if (settings && !settings.isDestroyed()) {
    settings.focus();
    return;
  }
  settings = page('settings.html', { width: 420, height: 320, parent: main, title: 'Settings' });
}

function broadcast(channel, value) {
  BrowserWindow.getAllWindows().forEach((w) => w.webContents.send(channel, value));
}

ipcMain.handle('notes:list', () => new Promise((resolve) => setTimeout(() => resolve(readStore().notes), LOAD_DELAY_MS)));
ipcMain.handle('notes:get', (_e, id) => readStore().notes.find((n) => n.id === id));
ipcMain.handle('notes:save', (_e, note) => {
  const store = readStore();
  const saved = note.id ? note : { ...note, id: store.nextId++ };
  store.notes = [...store.notes.filter((n) => n.id !== saved.id), saved].sort((a, b) => a.id - b.id);
  writeStore(store);
  broadcast('notes:changed', store.notes);
  return saved;
});
ipcMain.handle('notes:delete', (_e, id) => {
  const store = readStore();
  store.notes = store.notes.filter((n) => n.id !== id);
  writeStore(store);
  broadcast('notes:changed', store.notes);
});
ipcMain.handle('settings:get', () => readStore().settings);
ipcMain.handle('settings:set', (_e, value) => {
  const store = readStore();
  store.settings = { ...store.settings, ...value };
  writeStore(store);
  broadcast('settings:changed', store.settings);
});
ipcMain.on('settings:open', openSettings);

app.whenReady().then(() => {
  Menu.setApplicationMenu(Menu.buildFromTemplate([
    { label: 'File', submenu: [
      { id: 'new-note', label: 'New Note', accelerator: 'CmdOrCtrl+N', click: () => main.webContents.send('menu:new-note') },
      { role: 'quit' },
    ] },
    { label: 'View', submenu: [{ id: 'open-settings', label: 'Settings', accelerator: 'CmdOrCtrl+,', click: openSettings }] },
    { label: 'Help', submenu: [{ id: 'about', label: 'About Field Notes', click: () => dialog.showMessageBox(main, { message: 'Field Notes 1.0' }) }] },
  ]));
  main = page('index.html', { title: 'Field Notes' });
  main.webContents.setWindowOpenHandler(({ url }) => (url.includes('note.html')
    ? { action: 'allow', overrideBrowserWindowOptions: { width: 480, height: 360, webPreferences: { preload: path.join(__dirname, 'preload.js'), contextIsolation: true, sandbox: true } } }
    : { action: 'deny' }));
});
app.on('window-all-closed', () => app.quit());

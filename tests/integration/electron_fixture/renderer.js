const api = window.fieldNotes;
const $ = (id) => document.getElementById(id);
const state = { notes: [], current: null, tab: 'active', confirmDelete: true };

function render() {
  const query = $('search').value.toLowerCase();
  const shown = state.notes.filter((n) => (state.tab === 'archived') === n.archived
    && (n.title + ' ' + n.body).toLowerCase().includes(query));
  $('notes').replaceChildren(...shown.map((n) => {
    const item = document.createElement('li');
    const open = document.createElement('button');
    open.textContent = n.tag ? `${n.title} · ${n.tag}` : n.title;
    open.addEventListener('click', () => edit(n));
    item.append(open);
    return item;
  }));
  if (!shown.length) {
    $('notes').replaceChildren(Object.assign(document.createElement('li'), { textContent: query ? 'No match' : 'No notes' }));
  }
}

function edit(note) {
  state.current = note;
  $('editor').hidden = false;
  $('title').value = note.title;
  $('body').value = note.body;
  $('tag').value = note.tag;
  $('archived').checked = note.archived;
  $('attachments').textContent = note.files.length ? 'Attached: ' + note.files.join(', ') : '';
  $('title').focus();
}

function say(text) {
  $('status').textContent = text;
}

function applySettings(settings) {
  state.confirmDelete = settings.confirmDelete;
  document.body.dataset.theme = settings.theme;
  $('theme').textContent = 'Theme: ' + settings.theme;
}

function newNote() {
  edit({ id: null, title: '', body: '', tag: '', archived: false, files: [] });
}

$('new').addEventListener('click', newNote);
api.on('menu:new-note', newNote);
$('settings').addEventListener('click', api.openSettings);
$('search').addEventListener('input', render);
for (const tab of ['active', 'archived']) {
  $('tab-' + tab).addEventListener('click', () => {
    state.tab = tab;
    $('tab-active').setAttribute('aria-selected', String(tab === 'active'));
    $('tab-archived').setAttribute('aria-selected', String(tab === 'archived'));
    render();
  });
}
$('attach').addEventListener('click', () => $('files').click());
$('files').addEventListener('change', () => {
  state.current.files = [...$('files').files].map((f) => f.name);
  $('attachments').textContent = 'Attached: ' + state.current.files.join(', ');
});
$('editor').addEventListener('submit', async (event) => {
  event.preventDefault();
  const saved = await api.save({
    ...state.current, title: $('title').value, body: $('body').value, tag: $('tag').value, archived: $('archived').checked,
  });
  state.current = saved;
  say(`Saved "${saved.title}"`);
});
$('delete').addEventListener('click', async () => {
  if (!state.current?.id) {
    return;
  }
  if (state.confirmDelete && !confirm(`Delete "${state.current.title}"?`)) {
    say('Kept');
    return;
  }
  await api.remove(state.current.id);
  $('editor').hidden = true;
  say('Deleted');
});
$('pop-out').addEventListener('click', () => {
  if (state.current?.id) {
    window.open(`note.html?id=${state.current.id}`);
  }
});
$('export').addEventListener('click', () => {
  const rows = [['title', 'tag', 'archived'], ...state.notes.map((n) => [n.title, n.tag, n.archived])];
  const field = (value) => (/[",\n]/.test(value) ? `"${String(value).replaceAll('"', '""')}"` : value);
  const link = document.createElement('a');
  link.href = window.URL.createObjectURL(new Blob([rows.map((r) => r.map(field).join(',')).join('\n') + '\n'], { type: 'text/csv' }));
  link.download = 'field-notes.csv';
  link.click();
});
api.on('notes:changed', (notes) => {
  state.notes = notes;
  render();
});
api.on('settings:changed', applySettings);

api.settings().then(applySettings);
api.list().then((notes) => {
  state.notes = notes;
  $('loading').remove();
  render();
});

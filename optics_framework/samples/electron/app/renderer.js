const list = document.getElementById('notes');
const note = document.getElementById('note');

document.getElementById('save').addEventListener('click', () => {
  const item = document.createElement('li');
  item.textContent = `Saved: ${note.value}`;
  list.append(item);
  note.value = '';
});

document.getElementById('clear').addEventListener('click', () => {
  if (confirm('Clear all notes?')) {
    list.replaceChildren();
  }
});

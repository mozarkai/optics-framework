const id = Number(new URLSearchParams(location.search).get('id'));
window.fieldNotes.get(id).then((note) => {
  document.title = 'Note: ' + note.title;
  document.getElementById('title').textContent = note.title;
  document.getElementById('body').textContent = note.body;
});

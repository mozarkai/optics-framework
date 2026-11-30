window.fieldNotes.settings().then((s) => {
  document.querySelector(`input[value="${s.theme}"]`).checked = true;
  document.getElementById('confirm').checked = s.confirmDelete;
});
document.getElementById('apply').addEventListener('click', async () => {
  await window.fieldNotes.setSettings({
    theme: document.querySelector('input[name="theme"]:checked').value,
    confirmDelete: document.getElementById('confirm').checked,
  });
  window.close();
});

// Manual appearance only. Storage failure must never prevent library use.
const appearanceKey = 'rockwell-library.appearance.v1';
const appearances = ['green-black', 'pure-black', 'light-neutral', 'light-warm'];
function applyAppearance(value) {
  document.documentElement.dataset.theme = appearances.includes(value) ? value : 'green-black';
}
try { applyAppearance(localStorage.getItem(appearanceKey)); }
catch { applyAppearance('green-black'); }
document.addEventListener('DOMContentLoaded', () => {
  const picker = document.getElementById('appearance');
  picker.value = document.documentElement.dataset.theme;
  picker.addEventListener('change', () => {
    applyAppearance(picker.value);
    try { localStorage.setItem(appearanceKey, picker.value); } catch {}
  });
  document.addEventListener('keydown', event => {
    if (event.key === '/' && !event.ctrlKey && !event.metaKey && !event.altKey &&
        !event.target.closest('input, textarea, select, [contenteditable]')) {
      event.preventDefault();
      document.getElementById('q').focus();
    }
  });
});

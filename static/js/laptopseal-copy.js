// "Copy" buttons: <button data-copy="element-id" data-label="Copy key">. Copies that element's text.
(() => {
  'use strict';
  function selectText(element) {
    const range = document.createRange();
    range.selectNodeContents(element);
    const selection = window.getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
  }
  async function copy(element) {
    const text = element.textContent.trim();
    if (navigator.clipboard && window.isSecureContext) {
      try { await navigator.clipboard.writeText(text); return true; } catch (_) { /* fall back */ }
    }
    selectText(element);
    try { return document.execCommand('copy'); } catch (_) { return false; }
  }
  for (const button of document.querySelectorAll('[data-copy]')) {
    button.addEventListener('click', async () => {
      const target = document.getElementById(button.getAttribute('data-copy'));
      if (!target) return;
      const label = button.getAttribute('data-label') || button.textContent;
      const ok = await copy(target);
      if (!ok) selectText(target);               // leave it selected so Ctrl+C works
      button.textContent = ok ? 'Copied' : 'Press Ctrl+C';
      setTimeout(() => { button.textContent = label; }, 2500);
    });
  }
})();

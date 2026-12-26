(() => {
  // Busy state and double-submit guard. Runs after page handlers; never disables fields.
  const busy = new Set();
  const clear = (form) => { busy.delete(form); form.querySelectorAll('[aria-busy]').forEach((b) => b.removeAttribute('aria-busy')); };
  window.addEventListener('submit', (event) => {
    const form = event.target;
    if (event.defaultPrevented || form.method === 'dialog' || form.target === '_blank') return;
    if (busy.has(form)) { event.preventDefault(); return; }
    busy.add(form);
    if (event.submitter) event.submitter.setAttribute('aria-busy', 'true');
    setTimeout(() => clear(form), 10000);
  });
  window.addEventListener('pageshow', () => [...busy].forEach(clear));

  const button = (cls, text, label) => {
    const b = document.createElement('button');
    b.type = 'button'; b.className = cls; b.textContent = text;
    if (label) b.setAttribute('aria-label', label);
    return b;
  };
  document.querySelectorAll('.notice[role="status"]').forEach((notice) => {
    const close = button('jp-x', '×', 'Dismiss message');
    close.addEventListener('click', () => notice.remove());
    notice.append(close);
  });
  document.querySelectorAll('input[type="password"]').forEach((input) => {
    // Skip fields that already have their own show/hide button.
    const box = input.closest('label') || input.parentElement;
    if (box.querySelector('button') || box.parentElement.querySelector('[aria-controls="' + input.id + '"], .inputbox button')) return;
    const toggle = button('jp-pw', 'Show password');
    toggle.addEventListener('click', () => {
      const show = input.type === 'password';
      input.type = show ? 'text' : 'password';
      toggle.textContent = show ? 'Hide password' : 'Show password';
    });
    (input.closest('label') || input).after(toggle);
  });
  // Quick filter for long tables, with a no-results state.
  document.querySelectorAll('table').forEach((table) => {
    const rows = table.tBodies[0] ? [...table.tBodies[0].rows] : [];
    if (rows.length < 9) return;
    const input = document.createElement('input');
    input.type = 'search'; input.className = 'jp-filter'; input.placeholder = 'Filter the rows on this page';
    input.setAttribute('aria-label', input.placeholder);
    const none = document.createElement('p');
    none.className = 'sub'; none.setAttribute('role', 'status');
    input.addEventListener('input', () => {
      const query = input.value.trim().toLowerCase();
      let shown = 0;
      rows.forEach((row) => { row.hidden = !row.textContent.toLowerCase().includes(query); if (!row.hidden) shown += 1; });
      none.textContent = shown ? '' : 'No rows match your filter.';
    });
    table.before(input); table.after(none);
  });
  const top = button('jp-top', '↑', 'Back to top');
  top.hidden = true;
  top.addEventListener('click', () => window.scrollTo({top: 0}));
  document.body.append(top);
  addEventListener('scroll', () => { top.hidden = scrollY < 700; }, {passive: true});
})();

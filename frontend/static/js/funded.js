(() => {
  const list = document.querySelector('[data-fd-list]');
  const controls = document.querySelector('[data-fd-controls]');
  if (!list || !controls) return;

  const cards = Array.from(list.querySelectorAll('.fd-card'));
  const count = document.querySelector('[data-count]');
  const empty = document.querySelector('[data-empty]');
  const select = controls.querySelector('[data-sort]');
  const chips = Array.from(controls.querySelectorAll('[data-filter]'));
  const DAY = 86400000;
  const RANK = { top: 0, hiring: 1, waiting: 2, lead: 3 };
  let filter = 'all';

  const relative = (days) => {
    if (days <= 0) return 'today';
    if (days === 1) return 'yesterday';
    if (days < 30) return days + ' days ago';
    const months = Math.round(days / 30);
    return months === 1 ? '1 month ago' : months + ' months ago';
  };

  cards.forEach((card) => {
    const ts = Date.parse(card.dataset.date);
    if (Number.isNaN(ts)) { card.dataset.ts = '0'; return; }
    card.dataset.ts = String(ts);
    const days = Math.floor((Date.now() - ts) / DAY);
    const rel = card.querySelector('[data-rel]');
    if (rel) rel.textContent = relative(days);
    if (days <= 7) {
      const tag = document.createElement('span');
      tag.className = 'fd-new';
      tag.textContent = 'New';
      const when = card.querySelector('.fd-when');
      if (when) when.append(tag);
    }
  });

  const num = (card, key) => Number(card.dataset[key]) || 0;
  const sorters = {
    newest: (a, b) => num(b, 'ts') - num(a, 'ts'),
    roles: (a, b) => num(b, 'jobs') - num(a, 'jobs') || num(b, 'ts') - num(a, 'ts'),
    score: (a, b) => num(b, 'score') - num(a, 'score') || num(b, 'ts') - num(a, 'ts'),
    priority: (a, b) => RANK[a.dataset.state] - RANK[b.dataset.state] || num(b, 'score') - num(a, 'score') || num(b, 'ts') - num(a, 'ts'),
  };
  const matches = {
    all: () => true,
    hiring: (c) => c.dataset.state === 'top' || c.dataset.state === 'hiring',
    strong: (c) => c.dataset.state === 'top',
    lead: (c) => c.dataset.state === 'lead',
  };

  const render = () => {
    const ordered = cards.slice().sort(sorters[select.value] || sorters.newest);
    let shown = 0;
    ordered.forEach((card) => {
      const ok = matches[filter](card);
      card.hidden = !ok;
      if (ok) shown += 1;
      list.appendChild(card);
    });
    count.hidden = false;
    count.textContent = 'Showing ' + shown + ' of ' + cards.length + (cards.length === 1 ? ' company' : ' companies');
    empty.hidden = shown !== 0;
  };

  chips.forEach((chip) => chip.addEventListener('click', () => {
    filter = chip.dataset.filter;
    chips.forEach((c) => c.setAttribute('aria-pressed', String(c === chip)));
    render();
  }));
  select.addEventListener('change', render);
  const reset = document.querySelector('[data-reset]');
  if (reset) reset.addEventListener('click', () => {
    filter = 'all';
    chips.forEach((c) => c.setAttribute('aria-pressed', String(c.dataset.filter === 'all')));
    render();
  });

  controls.hidden = false;
  render();
})();

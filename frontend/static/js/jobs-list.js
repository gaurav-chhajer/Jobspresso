(() => {
  'use strict';
  const root = document.getElementById('match-list');
  const status = document.getElementById('job-selection-status');
  let panel = document.getElementById('job-detail');
  if (!root || !root.classList.contains('jl') || !panel) return;

  const slider = document.getElementById('jobs-score');
  if (slider) {
    const updateScoreSlider = () => {
      const min = Number(slider.min);
      const max = Number(slider.max);
      const range = max - min;
      const progress = range > 0 ? Math.max(0, Math.min(100, ((Number(slider.value) - min) / range) * 100)) : 0;
      slider.style.setProperty('--score-progress', `${progress}%`);
      if (slider.nextElementSibling) slider.nextElementSibling.value = `${slider.value}%`;
    };
    slider.addEventListener('input', updateScoreSlider);
    updateScoreSlider();
  }

  const LIMIT = 20;
  const sections = [...root.querySelectorAll('[data-tier-section]')];
  const stats = [...root.querySelectorAll('[data-filter]')];
  const quick = root.querySelector('[data-quick]');
  const sortSelect = root.querySelector('[data-sort]');
  const toolbar = root.querySelector('[data-toolbar]');
  const nomatch = root.querySelector('[data-nomatch]');
  const clears = [...root.querySelectorAll('[data-clear]')];
  const rows = [...root.querySelectorAll('[data-job-row]')];
  const expanded = new Set();
  let tier = 'all';
  rows.forEach((row, i) => { row.dataset.i = String(i); });

  const byBest = (a, b) => Number(a.dataset.i) - Number(b.dataset.i);
  const byScore = (a, b) => Number(b.dataset.score) - Number(a.dataset.score) || byBest(a, b);
  const byNewest = (a, b) => (Date.parse(b.dataset.ts) || 0) - (Date.parse(a.dataset.ts) || 0) || byBest(a, b);

  function apply() {
    const q = (quick ? quick.value : '').trim().toLowerCase();
    let anyShown = false;
    sections.forEach((section) => {
      const key = section.dataset.tierSection;
      const list = section.querySelector('[data-rows]');
      const sorted = [...list.children].sort(sortSelect && sortSelect.value === 'newest' ? byNewest : sortSelect && sortSelect.value === 'best' ? byScore : byBest);
      sorted.forEach((row) => list.appendChild(row));
      const matching = sorted.filter((row) => !q || row.dataset.text.includes(q));
      const limit = expanded.has(key) ? Infinity : LIMIT;
      const visible = new Set(matching.slice(0, limit));
      sorted.forEach((row) => { row.hidden = !visible.has(row); });
      const inTier = tier === 'all' || tier === key;
      section.hidden = !inTier || (q !== '' && matching.length === 0);
      if (!section.hidden) anyShown = true;
      if (q || tier === key) section.open = true;
      const count = section.querySelector('[data-tier-count]');
      if (count) count.textContent = String(matching.length);
      const more = section.querySelector('[data-more]');
      if (more) {
        const hiddenCount = matching.length - visible.size;
        more.hidden = hiddenCount <= 0;
        more.textContent = `Show ${Math.min(hiddenCount, 1000)} more`;
      }
    });
    stats.forEach((stat) => stat.setAttribute('aria-pressed', String(stat.dataset.filter === tier)));
    clears.forEach((button) => { if (button.closest('[data-toolbar]')) button.hidden = tier === 'all' && !q; });
    if (nomatch) nomatch.hidden = anyShown || !rows.length;
  }

  stats.forEach((stat) => stat.addEventListener('click', () => {
    const key = stat.dataset.filter;
    tier = key === 'all' || tier === key ? 'all' : key;
    apply();
  }));
  sections.forEach((section) => {
    const more = section.querySelector('[data-more]');
    if (more) more.addEventListener('click', () => { expanded.add(section.dataset.tierSection); apply(); });
  });
  if (quick) quick.addEventListener('input', apply);
  if (sortSelect) sortSelect.addEventListener('change', apply);
  clears.forEach((button) => button.addEventListener('click', () => {
    tier = 'all';
    if (quick) quick.value = '';
    apply();
  }));
  if (toolbar) toolbar.hidden = false;
  root.classList.add('is-interactive');
  apply();

  // ---- open a match in the side panel without leaving the list ----
  const stacked = window.matchMedia('(max-width: 1099px)');
  let pending;
  let sequence = 0;

  function highlight(jobId) {
    rows.forEach((row) => {
      const link = row.querySelector('[data-job-link]');
      const selected = !!link && new URL(link.href, window.location.href).searchParams.get('job') === jobId;
      row.classList.toggle('is-selected', selected);
      if (link) {
        if (selected) link.setAttribute('aria-current', 'true');
        else link.removeAttribute('aria-current');
      }
    });
  }

  async function select(url, push, quiet) {
    const request = ++sequence;
    if (pending) pending.abort();
    const controller = new AbortController();
    pending = controller;
    const timeout = window.setTimeout(() => controller.abort(), 8000);
    panel.setAttribute('aria-busy', 'true');
    panel.inert = true;
    panel.scrollTop = 0;
    if (!quiet && stacked.matches) panel.scrollIntoView({block: 'start'});
    if (status) status.textContent = 'Loading selected match...';
    try {
      const response = await fetch(url.href, {signal: controller.signal, cache: 'no-store', redirect: 'error'});
      if (!response.ok) throw new Error('match_unavailable');
      const page = new DOMParser().parseFromString(await response.text(), 'text/html');
      const next = page.getElementById('job-detail');
      const requested = url.searchParams.get('job');
      if (!next || !next.dataset.jobId || (requested && next.dataset.jobId !== requested)) throw new Error('match_unavailable');
      if (request !== sequence) return;
      const replacement = document.importNode(next, true);
      if (push) window.history.pushState(null, '', url.href);
      panel.replaceWith(replacement);
      panel = replacement;
      panel.scrollTop = 0;
      highlight(panel.dataset.jobId);
      if (!quiet) {
        if (stacked.matches) panel.scrollIntoView({block: 'start'});
        panel.focus({preventScroll: true});
        if (status) status.textContent = 'Selected match updated.';
      }
    } catch (error) {
      if (request !== sequence) return;
      if (status) status.textContent = 'Could not load the selected match. Previous details remain visible. Try again or reload to sign in.';
    } finally {
      window.clearTimeout(timeout);
      if (request === sequence) {
        panel.removeAttribute('aria-busy');
        panel.inert = false;
        pending = null;
      }
    }
  }

  root.addEventListener('click', (event) => {
    if (event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    const link = event.target.closest('[data-job-link]');
    if (!link || !root.contains(link)) return;
    event.preventDefault();
    select(new URL(link.href, window.location.href), true, false);
  });
  window.addEventListener('popstate', () => window.location.reload());
  window.addEventListener('pagehide', () => {
    sequence += 1;
    if (pending) pending.abort();
    pending = null;
    panel.removeAttribute('aria-busy');
    panel.inert = false;
  });

  // On wide screens show the best match straight away so the side panel is never empty.
  // J / K and the Next role button step through the visible roles.
  function move(delta) {
    const visible = [...root.querySelectorAll('[data-job-row]')].filter((row) => row.offsetParent !== null);
    if (!visible.length) return;
    const current = visible.findIndex((row) => row.classList.contains('is-selected'));
    const target = visible[Math.max(0, Math.min(visible.length - 1, current < 0 ? 0 : current + delta))];
    const link = target && target.querySelector('[data-job-link]');
    if (!link) return;
    target.scrollIntoView({block: 'nearest'});
    select(new URL(link.href, window.location.href), true, false);
  }
  root.addEventListener('click', (event) => {
    if (event.target.closest('[data-next-role]')) move(1);
  });
  document.addEventListener('keydown', (event) => {
    if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey) return;
    if (event.target.closest && event.target.closest('input, textarea, select, [contenteditable]')) return;
    if (event.key === 'j') move(1);
    else if (event.key === 'k') move(-1);
  });
  const tip = root.querySelector('[data-tip]');
  if (tip) tip.hidden = false;

  if (!panel.dataset.jobId && !stacked.matches) {
    const first = rows.find((row) => !row.hidden && row.dataset.score !== '-1');
    const link = first && first.querySelector('[data-job-link]');
    if (link) select(new URL(link.href, window.location.href), false, true);
  }
})();

(() => {
  'use strict';
  const root = document.getElementById('relevance-results');
  if (!root) return;
  const error = document.getElementById('relevance-error');
  let timer, controller, stopped = false;
  const pending = () => ['refreshing', 'indexing', 'waiting', 'reranking'].includes(root.querySelector('[data-state]')?.dataset.state);
  async function refresh() {
    clearTimeout(timer);
    controller?.abort();
    controller = new AbortController();
    const own = controller;
    try {
      const reply = await fetch(root.dataset.statusUrl, {signal: own.signal, cache: 'no-store', headers: {'Accept': 'application/json'}});
      if (!reply.ok || reply.redirected) throw new Error('Results unavailable');
      const result = await reply.json();
      if (typeof result.html !== 'string' || typeof result.status !== 'string') throw new Error('Invalid results');
      if (own !== controller || stopped) return;
      root.innerHTML = result.html;
      error.textContent = '';
      if (pending()) timer = setTimeout(refresh, 5000);
    } catch (failure) {
      if (failure.name !== 'AbortError') error.textContent = 'Could not refresh results. Your last loaded matches are still shown. Use Refresh results to try again.';
    }
  }
  document.getElementById('relevance-refresh').addEventListener('click', refresh);
  window.addEventListener('pagehide', () => {stopped = true; clearTimeout(timer); controller?.abort();});
  window.addEventListener('pageshow', () => {stopped = false; if (pending()) refresh();});
})();

(() => {
  const billing = document.getElementById('reach-out-billing');
  const status = billing.querySelector('[data-status]');
  const buttons = [...billing.querySelectorAll('button')];

  function setBusy(busy) {
    buttons.forEach(button => { button.disabled = busy; });
  }

  async function post(url, payload) {
    const response = await fetch(url, {
      method: 'POST',
      credentials: 'same-origin',
      headers: {'Content-Type': 'application/json', 'X-CSRF-Token': billing.dataset.csrf},
      body: JSON.stringify(payload),
      signal: AbortSignal.timeout(30000)
    });
    if (response.status === 403) throw new Error('Reload this page and sign in if prompted.');
    if (!(response.headers.get('Content-Type') || '').includes('application/json')) {
      throw new Error('Billing is temporarily unavailable. Try again shortly.');
    }
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || 'Billing is temporarily unavailable.');
    return data;
  }

  billing.querySelector('[data-cancel-subscription]')?.addEventListener('click', async () => {
    setBusy(true);
    try {
      await post(billing.dataset.cancel, {});
      status.textContent = 'Cancellation requested. Refresh this page to check your subscription status.';
    } catch (error) {
      status.textContent = error.message;
      setBusy(false);
    }
  });
})();

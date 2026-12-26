(() => {
  'use strict';
  const root = document.getElementById('ro');
  const dataElement = document.getElementById('reach-data');
  if (!root || !dataElement) return;
  const element = (id) => document.getElementById(id);
  let data;
  try { data = JSON.parse(dataElement.textContent); }
  catch (error) { element('ro-live').textContent = 'The contact data could not be loaded. Reload this page.'; return; }
  root.querySelectorAll('[data-reach-out-action]').forEach((form) => {
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      const button = form.querySelector('button');
      const others = [...root.querySelectorAll('[data-reach-out-action] button[type="submit"]')];
      others.forEach((item) => { item.disabled = true; });
      const label = button.textContent;
      button.textContent = 'Looking up…';
      element('ro-live').textContent = 'Looking up the contact…';
      try {
        const body = new FormData(form);
        const signal = AbortSignal.timeout(85000);
        while (!signal.aborted) {
          const response = await fetch(form.action, {method: 'POST', credentials: 'same-origin', body, signal});
          if (response.status === 202) {
            const { lookup_id } = await response.json();
            if (typeof lookup_id !== 'string' || !/^[a-f0-9]{32}$/.test(lookup_id)) {
              throw new Error('The lookup could not be checked. Reload the page and try again.');
            }
            body.set('lookup_id', lookup_id);
            await new Promise(resolve => window.setTimeout(resolve, 2000));
            continue;
          }
          if (!response.ok) {
            const result = response.headers.get('Content-Type')?.includes('application/json') ? await response.json() : {};
            throw new Error(result.error || 'The request failed. Reload the page and try again.');
          }
          window.location.reload();
          return;
        }
        throw signal.reason;
      } catch (error) {
        element('ro-live').textContent = error.name === 'TimeoutError'
          ? 'The lookup is taking longer than expected. Try again to check its status.'
          : error.message;
        others.forEach((item) => { item.disabled = false; });
        button.textContent = label;
        if (/No verified email/.test(error.message)) button.replaceWith('No verified email · not charged');
      }
    });
  });
  if (!data.contacts.length) return;
  const groups = [['founder', 'Founders'], ['talent', 'Talent acquisition'], ['team', 'Team members']];
  const selected = new Set();
  const drafts = new Map();
  const pending = new Map();
  let step = 'choose';
  let filter = 'all';
  let index = 0;
  let reviewIndex = 0;
  const people = () => data.contacts.filter((contact) => selected.has(contact.id));
  const current = () => people()[index];
  const say = (message) => { element('ro-live').textContent = message; };
  const isProviderRecord = (contact) => contact.evidence.startsWith('Prospeo verification: VERIFIED;');
  function node(tag, attributes, ...children) {
    const result = document.createElement(tag);
    Object.entries(attributes).forEach(([key, value]) => {
      if (key.startsWith('on')) result.addEventListener(key.slice(2), value);
      else if (key === 'checked' || key === 'disabled') result[key] = value;
      else result.setAttribute(key, String(value));
    });
    children.flat().forEach((child) => result.append(typeof child === 'string' ? document.createTextNode(child) : child));
    return result;
  }
  async function copyText(text) {
    try { await navigator.clipboard.writeText(text); say('Copied to clipboard.'); }
    catch (error) { say('Clipboard unavailable. Select the text and copy it manually.'); }
  }
  function selectionFooter() {
    element('ro-count').textContent = selected.size + ' selected';
    element('ro-start').disabled = selected.size === 0;
    element('ro-start').textContent = selected.size ? 'Write ' + selected.size + (selected.size === 1 ? ' email' : ' emails') : 'Select people to write to';
  }
  function renderPeople() {
    const query = element('ro-q').value.trim().toLowerCase();
    const visible = data.contacts.filter((contact) => (filter === 'all' || contact.group === filter) &&
      (contact.name + ' ' + contact.title + ' ' + contact.email).toLowerCase().includes(query));
    element('ro-tabs').replaceChildren(...[['all', 'All'], ...groups.filter(([key]) => data.contacts.some((contact) => contact.group === key))].map(([key, label]) =>
      node('button', {type: 'button', class: 'ro-tab', 'aria-pressed': String(filter === key), onclick: () => { filter = key; renderPeople(); }},
        label + ' ' + (key === 'all' ? data.contacts.length : data.contacts.filter((contact) => contact.group === key).length))));
    const container = element('ro-people');
    container.replaceChildren();
    groups.forEach(([key, label]) => {
      const rows = visible.filter((contact) => contact.group === key);
      if (!rows.length) return;
      const allSelected = rows.every((contact) => selected.has(contact.id));
      container.append(node('div', {class: 'ro-gh'}, node('span', {class: 'ro-lbl'}, label + ' \u00b7 ' + rows.length + (rows.length === 1 ? ' person' : ' people')),
        node('button', {type: 'button', class: 'btn ghost', onclick: () => {
          rows.forEach((contact) => { if (allSelected) selected.delete(contact.id); else selected.add(contact.id); }); renderPeople();
        }}, allSelected ? 'Clear group' : 'Select group')));
      rows.forEach((contact) => {
        const id = 'ro-contact-' + contact.id;
        const initials = contact.name.split(/\s+/).slice(0, 2).map((part) => part[0]).join('').toUpperCase();
        container.append(node('div', {class: 'ro-row'},
          node('input', {id, type: 'checkbox', checked: selected.has(contact.id), onchange: (event) => {
            if (event.target.checked) selected.add(contact.id); else selected.delete(contact.id); selectionFooter();
          }}),
          node('label', {for: id}, node('span', {class: 'ro-av', 'aria-hidden': 'true'}, initials),
            node('span', {}, node('b', {}, contact.name), node('span', {class: 'ro-m'}, ' \u00b7 ' + contact.title), node('br', {}),
              contact.email, ...(isProviderRecord(contact) ? [] : [' ', node('span', {class: 'ro-b is-l'}, 'Published')]))),
          node('a', {class: 'ro-m ro-src', href: contact.sourceUrl, target: '_blank', rel: 'noopener noreferrer'}, 'Source record'),
          node('button', {type: 'button', class: 'btn ghost', onclick: () => copyText(contact.email)}, 'Copy email'),
          node('button', {type: 'button', class: 'btn ghost', onclick: () => { selected.clear(); selected.add(contact.id); startWriting(); }}, 'Write email')));
      });
    });
    if (!visible.length) container.append(node('p', {class: 'ro-empty', role: 'status'}, data.contacts.length ? 'No people match your search.' : 'Saved contacts will appear here after discovery.'));
    selectionFooter();
  }
  function go(next) {
    step = next;
    ['choose', 'write', 'review'].forEach((key, position) => {
      element('ro-' + key).hidden = key !== step;
      const marker = root.querySelector('[data-step="' + key + '"]');
      marker.classList.toggle('is-done', position < ['choose', 'write', 'review'].indexOf(step));
      if (key === step) marker.setAttribute('aria-current', 'step'); else marker.removeAttribute('aria-current');
    });
    if (step === 'choose') renderPeople();
    if (step === 'write') renderCompose();
    if (step === 'review') renderReview();
    element('ro-' + step).querySelector('[data-focus]').focus({preventScroll: true});
    window.scrollTo(0, 0);
  }
  function startWriting() { index = 0; go('write'); }
  async function generateDraft(contact) {
    const draft = drafts.get(contact.id);
    const purpose = draft.purpose;
    const controller = new AbortController();
    pending.set(contact.id, controller);
    draft.loading = true;
    draft.error = '';
    draft.needsSignIn = false;
    renderCompose();
    const timer = window.setTimeout(() => controller.abort(), 210000);
    try {
      const response = await fetch(data.draftUrl, {method: 'POST', credentials: 'same-origin', signal: controller.signal,
        headers: {'Content-Type': 'application/json', 'X-CSRF-Token': root.dataset.csrf}, body: JSON.stringify({contact_id: contact.id, purpose})});
      if (response.status === 401) {
        draft.needsSignIn = true;
        throw new Error('Your session expired. Copy any edited drafts, sign in again, then reload this page.');
      }
      if (response.status === 403) throw new Error('The form expired or access changed. Copy any edited drafts, then reload this page.');
      if (!(response.headers.get('content-type') || '').toLowerCase().includes('application/json')) {
        throw new Error('The server returned an unexpected response.');
      }
      let result;
      try { result = await response.json(); }
      catch (error) { throw new Error('The server returned an invalid draft response.'); }
      if (!response.ok) throw new Error(result && typeof result.error === 'string' ? result.error : 'The AI draft could not be generated.');
      if (!result || typeof result.subject !== 'string' || typeof result.body !== 'string') throw new Error('The draft response was invalid.');
      draft.subject = result.subject;
      draft.body = result.body;
      draft.generatedPurpose = purpose;
    } catch (error) { draft.error = error.message + (draft.needsSignIn || /retry/i.test(error.message) ? '' : ' You can retry or write your own draft.'); }
    finally { window.clearTimeout(timer); pending.delete(contact.id); draft.loading = false; }
    if (step === 'write' && current().id === contact.id) renderCompose();
    if (step === 'review') renderReview();
  }
  function renderCompose() {
    const contact = current();
    if (!contact) { go('choose'); return; }
    if (!drafts.has(contact.id)) {
      drafts.set(contact.id, {subject: '', body: '', purpose: 'job_enquiry', generatedPurpose: null, loading: false, error: ''});
      generateDraft(contact);
      return;
    }
    const draft = drafts.get(contact.id);
    element('ro-pos').textContent = 'EMAIL ' + (index + 1) + ' OF ' + people().length;
    element('ro-write-h').textContent = 'Write to ' + contact.name;
    element('ro-to').textContent = contact.name + ', ' + contact.title + ' \u00b7 ' + contact.email;
    element('ro-verification').hidden = isProviderRecord(contact);
    element('ro-purpose').value = draft.purpose;
    element('ro-purpose').disabled = draft.loading;
    element('ro-purpose-pending').hidden = !draft.generatedPurpose || draft.generatedPurpose === draft.purpose;
    element('ro-subject').value = draft.subject;
    element('ro-body').value = draft.body;
    element('ro-subject').disabled = draft.loading;
    element('ro-body').disabled = draft.loading;
    element('ro-load').hidden = !draft.loading;
    element('ro-draft-err').hidden = !draft.error;
    element('ro-draft-err').textContent = draft.error;
    element('ro-sign-in').hidden = !draft.needsSignIn;
    element('ro-regen').disabled = draft.loading;
    element('ro-copy').disabled = draft.loading || !draft.subject.trim() || !draft.body.trim();
    element('ro-prev').disabled = index === 0;
    element('ro-next').disabled = draft.loading;
    element('ro-next').textContent = index < people().length - 1 ? 'Next person' : 'Review emails';
  }
  function renderReview() {
    const list = people();
    reviewIndex = Math.min(reviewIndex, list.length - 1);
    const contact = list[reviewIndex];
    const draft = drafts.get(contact.id);
    element('ro-rtabs').replaceChildren(...list.map((person, position) => node('button', {type: 'button', class: 'ro-tab', 'aria-pressed': String(position === reviewIndex),
      onclick: () => { reviewIndex = position; renderReview(); }}, person.name)));
    element('ro-r-to').textContent = contact.name + ' \u00b7 ' + contact.email;
    element('ro-r-subject').textContent = draft.subject;
    element('ro-r-body').textContent = draft.body;
    element('ro-r-source').href = contact.sourceUrl;
    element('ro-r-source').textContent = isProviderRecord(contact) ? 'Prospeo verification record' : 'Published source';
    element('ro-r-evidence').textContent = contact.evidence;
    element('ro-r-copy').disabled = draft.loading || !draft.subject.trim() || !draft.body.trim();
  }
  function copyDraft(position) {
    const draft = drafts.get(people()[position].id);
    copyText('Subject: ' + draft.subject + '\n\n' + draft.body);
  }
  element('ro-q').addEventListener('input', renderPeople);
  element('ro-start').addEventListener('click', startWriting);
  element('ro-back-people').addEventListener('click', () => go('choose'));
  element('ro-prev').addEventListener('click', () => { index -= 1; renderCompose(); });
  element('ro-next').addEventListener('click', () => { if (index < people().length - 1) { index += 1; renderCompose(); } else { reviewIndex = 0; go('review'); } });
  element('ro-subject').addEventListener('input', (event) => {
    const draft = drafts.get(current().id);
    draft.subject = event.target.value;
    element('ro-copy').disabled = !draft.subject.trim() || !draft.body.trim();
  });
  element('ro-body').addEventListener('input', (event) => {
    const draft = drafts.get(current().id);
    draft.body = event.target.value;
    element('ro-copy').disabled = !draft.subject.trim() || !draft.body.trim();
  });
  element('ro-regen').addEventListener('click', () => generateDraft(current()));
  element('ro-purpose').addEventListener('change', (event) => {
    const draft = drafts.get(current().id);
    draft.purpose = event.target.value;
    element('ro-purpose-pending').hidden = draft.generatedPurpose === draft.purpose;
  });
  element('ro-copy').addEventListener('click', () => copyDraft(index));
  element('ro-r-copy').addEventListener('click', () => copyDraft(reviewIndex));
  element('ro-r-edit').addEventListener('click', () => { index = reviewIndex; go('write'); });
  element('ro-back-edit').addEventListener('click', () => { index = 0; go('write'); });
  window.addEventListener('pagehide', () => pending.forEach((controller) => controller.abort()), {once: true});
  renderPeople();
})();

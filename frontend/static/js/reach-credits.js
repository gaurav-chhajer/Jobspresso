document.addEventListener('click', (event) => {
  if (event.target.closest('[data-open-packs]')) document.getElementById('rc-pop').showModal();
});

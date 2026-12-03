"use strict";
/* Submit company filters to the server so they run before pagination.
   Native GET submit buttons also work without JavaScript. */
(() => {
    const controls = document.getElementById("co-controls");
    if (!controls) return;

    controls.querySelectorAll("[data-filter]").forEach(chip => {
        chip.addEventListener("click", event => {
            event.preventDefault();
            const group = chip.closest("[data-group]").dataset.group;
            controls.querySelector('input[name="' + group + '"]').value = chip.dataset.filter;
            controls.requestSubmit();
        });
    });
    document.getElementById("co-sort").addEventListener("change", () => controls.requestSubmit());
})();

"use strict";

(() => {
    const controls = document.getElementById("company-search-controls");
    const grid = document.getElementById("company-options");
    if (!controls || !grid || !grid.dataset.searchUrl) return;

    const input = document.getElementById("company-search");
    const status = document.getElementById("company-search-status");
    const next = document.getElementById("company-view-more");
    const form = grid.closest("form");
    const selected = new Set();
    for (const checkbox of grid.querySelectorAll("input[type=checkbox]")) {
        if (checkbox.checked && !checkbox.disabled) selected.add(checkbox.value);
        checkbox.removeAttribute("name");
    }
    const values = document.createElement("div");
    values.hidden = true;
    grid.after(values);
    let page = 1, pages = 1, requestedPage = 1, generation = 0;
    let timer = null, controller = null, failed = false;

    function syncSelection() {
        const nodes = [...selected].sort((left, right) => Number(left) - Number(right)).map(id => {
            const hidden = document.createElement("input");
            hidden.type = "hidden";
            hidden.name = "companies";
            hidden.value = id;
            return hidden;
        });
        values.replaceChildren(...nodes);
    }

    function row(item) {
        const label = document.createElement("label");
        label.className = "chk";
        label.dataset.companyName = item.name;
        const checkbox = document.createElement("input");
        checkbox.type = "checkbox";
        checkbox.value = String(item.id);
        checkbox.checked = selected.has(checkbox.value);
        checkbox.disabled = !item.active;
        const name = document.createElement("span");
        name.textContent = item.name;
        if (!item.active) {
            const notice = document.createElement("small");
            notice.className = "co";
            notice.textContent = " · Automatic fetching unavailable";
            name.append(notice);
        }
        label.append(checkbox, name);
        return label;
    }

    async function load(target) {
        requestedPage = target;
        const current = ++generation;
        if (controller) controller.abort();
        controller = new AbortController();
        failed = false;
        next.disabled = true;
        grid.setAttribute("aria-busy", "true");
        status.textContent = "Searching companies… Your selections are retained.";
        try {
            const url = new URL(grid.dataset.searchUrl, location.origin);
            if (url.origin !== location.origin) throw new Error("Invalid company search origin");
            url.search = new URLSearchParams({q: input.value.trim(), p: String(target)}).toString();
            const response = await fetch(url, {credentials: "same-origin", signal: controller.signal});
            if (!response.ok || response.redirected) throw new Error("Company search unavailable");
            const data = await response.json();
            if (current !== generation) return;
            if (!data || !Array.isArray(data.items) || data.items.length > 12 ||
                !Number.isInteger(data.total) || data.total < data.items.length ||
                !Number.isInteger(data.page) || !Number.isInteger(data.pages) ||
                data.page < 1 || data.pages < data.page || data.pages > 5000 ||
                data.items.some(item => !item || !Number.isInteger(item.id) || item.id < 1 ||
                    item.id > 2147483647 || typeof item.name !== "string" || !item.name ||
                    item.name.length > 200 || typeof item.active !== "boolean") ||
                new Set(data.items.map(item => item.id)).size !== data.items.length) {
                throw new Error("Invalid company search response");
            }
            page = data.page;
            pages = data.pages;
            if (data.items.length) {
                const items = data.items.map(row);
                if (page === 1) grid.replaceChildren(...items);
                else grid.append(...items);
                const start = (page - 1) * 12 + 1;
                status.textContent = "Showing " + start.toLocaleString() + "–" +
                    (start + data.items.length - 1).toLocaleString() + " of " +
                    data.total.toLocaleString() + " companies. " + selected.size + " selected.";
            } else {
                const empty = document.createElement("p");
                empty.textContent = "No companies found. Try another name.";
                grid.replaceChildren(empty);
                status.textContent = "No companies found. " + selected.size + " selected companies are retained.";
            }
            next.hidden = pages <= 1;
            next.textContent = page >= pages ? "View fewer" : "View more";
            next.setAttribute("aria-expanded", String(page >= pages));
        } catch (error) {
            if (current !== generation || error.name === "AbortError") return;
            failed = true;
            status.textContent = "Company search is unavailable. Your selections are retained. Retry to load companies.";
            next.hidden = false;
            next.textContent = "Retry";
        } finally {
            if (current === generation) {
                next.disabled = false;
                grid.setAttribute("aria-busy", "false");
            }
        }
    }

    grid.addEventListener("change", event => {
        const checkbox = event.target;
        if (!(checkbox instanceof HTMLInputElement) || checkbox.type !== "checkbox" || checkbox.disabled) return;
        if (checkbox.checked && !selected.has(checkbox.value) && selected.size >= 1000) {
            checkbox.checked = false;
            status.textContent = "Choose at most 1,000 selected companies or use Any available company.";
            return;
        }
        if (checkbox.checked) selected.add(checkbox.value); else selected.delete(checkbox.value);
        syncSelection();
    });
    input.addEventListener("input", () => {
        clearTimeout(timer);
        if (controller) controller.abort();
        generation += 1;
        timer = setTimeout(() => load(1), 250);
    });
    input.addEventListener("keydown", event => {
        if (event.key === "Enter") {
            event.preventDefault();
            clearTimeout(timer);
            load(1);
        }
    });
    next.addEventListener("click", () => {
        if (failed) load(requestedPage);
        else load(page >= pages ? 1 : page + 1);
    });
    form.addEventListener("submit", syncSelection);
    window.addEventListener("pagehide", () => {
        clearTimeout(timer);
        if (controller) controller.abort();
    }, {once: true});
    syncSelection();
    controls.hidden = false;
    load(1);
})();

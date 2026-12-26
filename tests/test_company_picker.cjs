"use strict";

const assert = require("node:assert/strict");

function element(properties = {}) {
    return Object.assign({
        hidden: true,
        handlers: {},
        attributes: {},
        children: [],
        addEventListener(name, handler) { this.handlers[name] = handler; },
        setAttribute(name, value) { this.attributes[name] = value; },
        append(...children) { this.children.push(...children); },
        replaceChildren(...children) { this.children = children; }
    }, properties);
}

const companies = Array.from({length: 30}, (_, index) => ({
    id: index + 1, name: index === 29 ? "Cvent" : "Company " + index, active: index !== 28
}));
const form = element();
const controls = element();
const input = element({value: ""});
const status = element();
const more = element();
const initialSelection = element({value: "30", checked: true, removeAttribute() {}});
const grid = element({
    dataset: {searchUrl: "/settings/companies"},
    closest() { return form; },
    querySelectorAll() { return [initialSelection]; },
    after(values) { this.values = values; }
});
const elements = {
    "company-search-controls": controls, "company-search": input,
    "company-search-status": status, "company-view-more": more, "company-options": grid
};
const requests = [];
global.document = {
    getElementById(id) { return elements[id]; },
    createElement() { return element({dataset: {}}); }
};
global.location = {origin: "http://localhost"};
global.window = element();
global.fetch = async url => {
    const query = url.searchParams.get("q");
    const page = Number(url.searchParams.get("p"));
    requests.push([query, page]);
    const matches = companies.filter(company => company.name.toLowerCase().includes(query.toLowerCase()));
    return {ok: true, json: async () => ({
        items: matches.slice((page - 1) * 12, page * 12),
        total: matches.length, page, pages: Math.max(1, Math.ceil(matches.length / 12))
    })};
};

const settled = () => new Promise(resolve => setImmediate(resolve));
async function search(query) {
    input.value = query;
    let prevented = false;
    input.handlers.keydown({key: "Enter", preventDefault() { prevented = true; }});
    assert.equal(prevented, true);
    await settled();
}

async function run() {
    require("../frontend/static/js/companies.js");
    await settled();
    assert.equal(controls.hidden, false);
    assert.equal(grid.children.length, 12);
    more.handlers.click();
    await settled();
    assert.equal(grid.children.length, 24);
    more.handlers.click();
    await settled();
    assert.equal(grid.children.length, 30);
    assert.equal(grid.children[28].children[0].disabled, true);
    assert.equal(grid.children[29].children[0].checked, true);
    assert.equal(more.textContent, "View fewer");
    assert.equal(more.attributes["aria-expanded"], "true");
    more.handlers.click();
    await settled();
    assert.equal(grid.children.length, 12);
    await search("  CVEnt  ");
    assert.deepEqual(requests.at(-1), ["CVEnt", 1]);
    assert.equal(grid.children.length, 1);
    assert.equal(grid.children[0].children[0].checked, true);
    assert.equal(more.hidden, true);
    await search("<script>");
    assert.match(status.textContent, /No companies found/);
    assert.equal(grid.values.children[0].value, "30");
    await search("");
    assert.equal(grid.children.length, 12);
    assert.equal(grid.values.children[0].value, "30");
}

run().catch(error => { console.error(error); process.exitCode = 1; });

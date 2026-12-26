import assert from "node:assert/strict";
import { test } from "node:test";
import { onRequest } from "./functions/_middleware.js";

const secret = "a".repeat(64);
const origin = "https://jobspresso.pages.dev";
const env = { STUDENTCONNECT_CLOUDFLARE_PROXY_SECRET: secret };

async function fakeOrigin(url, options) {
    assert.equal(url.href, "https://gauravchhajer.pythonanywhere.com/account?test=1");
    assert.equal(options.redirect, "manual");
    assert.equal(options.cache, "no-store");
    assert.equal(options.headers.get("x-nf-sign"), null);
    assert.match(options.headers.get("X-Jobspresso-Cloudflare-Signature"), /^\d+\.[a-f0-9]{64}$/);
    assert.equal(options.headers.get("Cookie"), "session=sample");
    assert.equal(await new Response(options.body).text(), "csrf_token=test");
    return new Response(null, { status: 303, headers: [["Location", "https://gauravchhajer.pythonanywhere.com/dashboard"], ["Set-Cookie", "session=one; Secure; HttpOnly"], ["Set-Cookie", "other=two; Secure"]] });
}

async function testProxy() {
    const request = new Request(origin + "/account?test=1", { method: "POST", body: "csrf_token=test", headers: { Cookie: "session=sample", "x-nf-sign": "spoofed", "X-Jobspresso-Cloudflare-Signature": "spoofed" } });
    const response = await onRequest({ request, env }, fakeOrigin);
    assert.equal(response.status, 303);
    assert.equal(response.headers.get("Location"), origin + "/dashboard");
    assert.equal(response.headers.get("Cache-Control"), "no-store");
    assert.equal(response.headers.getSetCookie().length, 2);
}
test("forwards requests, signs proxy header and preserves cookies", testProxy);

async function mustNotFetch() {
    assert.fail("Unconfigured or preview host must not reach the upstream");
}
async function testDisabledHosts() {
    const preview = new Request("https://preview.jobspresso.pages.dev/");
    assert.equal((await onRequest({ request: preview, env }, mustNotFetch)).status, 404);
    assert.equal((await onRequest({ request: new Request(origin), env: {} }, mustNotFetch)).status, 503);
}
test("rejects preview hosts and missing secret", testDisabledHosts);

const PUBLIC_ORIGIN = "https://jobspresso.pages.dev";
const UPSTREAM_ORIGIN = "https://gauravchhajer.pythonanywhere.com";
const SIGNATURE_HEADER = "X-Jobspresso-Cloudflare-Signature";
const encoder = new TextEncoder();

export function validSecret(secret) {
    return typeof secret === "string" && /^[a-f0-9]{64}$/.test(secret);
}

export async function signRequest(secret, timestamp) {
    const key = await crypto.subtle.importKey("raw", encoder.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
    const signed = await crypto.subtle.sign("HMAC", key, encoder.encode(PUBLIC_ORIGIN + "|" + timestamp));
    let hex = "";
    for (const byte of new Uint8Array(signed)) {
        hex += byte.toString(16).padStart(2, "0");
    }
    return timestamp + "." + hex;
}

function errorResponse(message, status) {
    return new Response(message, { status, headers: { "Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-store" } });
}

function upstreamUrl(incoming) {
    const target = new URL(UPSTREAM_ORIGIN);
    target.pathname = incoming.pathname;
    target.search = incoming.search;
    return target;
}

function requestHeaders(request, signature) {
    const headers = new Headers(request.headers);
    const remove = ["host", "connection", "transfer-encoding", "forwarded", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-nf-sign", SIGNATURE_HEADER];
    for (const name of remove) {
        headers.delete(name);
    }
    headers.set(SIGNATURE_HEADER, signature);
    headers.set("Cache-Control", "no-store");
    return headers;
}

function proxyResponse(upstream) {
    const headers = new Headers(upstream.headers);
    headers.set("Cache-Control", "no-store");
    const location = headers.get("Location");
    if (location) {
        try {
            const target = new URL(location, UPSTREAM_ORIGIN);
            if (target.origin === UPSTREAM_ORIGIN && (location.startsWith("http") || location.startsWith("//"))) {
                headers.set("Location", PUBLIC_ORIGIN + target.pathname + target.search + target.hash);
            }
        } catch (error) {
            return errorResponse("Invalid upstream redirect.", 502);
        }
    }
    return new Response(upstream.body, { status: upstream.status, statusText: upstream.statusText, headers });
}

export async function onRequest(context, fetchOrigin = fetch) {
    const request = context.request;
    const incoming = new URL(request.url);
    if (incoming.origin !== PUBLIC_ORIGIN) {
        return errorResponse("This preview host is not configured for Jobspresso.", 404);
    }
    const secret = context.env.STUDENTCONNECT_CLOUDFLARE_PROXY_SECRET;
    if (!validSecret(secret)) {
        return errorResponse("Jobspresso proxy is not configured.", 503);
    }
    try {
        const signature = await signRequest(secret, Math.floor(Date.now() / 1000));
        const options = {
            method: request.method,
            headers: requestHeaders(request, signature),
            redirect: "manual",
            cache: "no-store"
        };
        if (request.method !== "GET" && request.method !== "HEAD") {
            options.body = request.body;
            options.duplex = "half";
        }
        const upstream = await fetchOrigin(upstreamUrl(incoming), options);
        return proxyResponse(upstream);
    } catch (error) {
        return errorResponse("Jobspresso is temporarily unavailable.", 502);
    }
}

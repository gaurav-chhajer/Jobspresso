# Cloudflare Pages proxy (optional)

This proxy preserves the existing Flask app, data, and PythonAnywhere origin. It only accepts the production address https://jobspresso.pages.dev, replaces incoming proxy signatures, forwards requests (including cookies, POST bodies and relative paths), does not cache personalized content, and rewrites absolute same-origin redirects. The proxy is not a replacement Python runtime.

Before rollout, verify that the origin hosting provider permits reverse-proxy traffic for your account. The documented PythonAnywhere custom-domain/DNS integration requires a paid account; this proxy is not that integration.

## Deployment

1. Back up the database and deploy the reviewed backend changes using the existing PythonAnywhere workflow. Do not alter STUDENTCONNECT_BASE_URL.
2. Generate a unique 64-character lowercase hexadecimal secret locally using `python -c "import secrets; print(secrets.token_hex(32))"`. Set STUDENTCONNECT_CLOUDFLARE_PROXY_SECRET in the private PythonAnywhere environment and in Cloudflare Pages **production** runtime as an encrypted secret. Never commit or share it.
3. Add https://jobspresso.pages.dev/auth/google/callback to the existing Google OAuth Web client authorized redirect URIs; keep the existing PythonAnywhere and Netlify URLs.
4. In Cloudflare Pages project Settings > Builds & deployments, set production branch to main, framework preset None, root directory cloudflare-proxy, build command exit 0, output directory public. Confirm the functions folder is detected in the deployment logs.
5. Redeploy. Check the production Pages URL (preview addresses deliberately return 404), direct PythonAnywhere URL, sign-in, sign-out, registration, Google OAuth, CSRF forms, resume uploads, job filters, and admin access. Keep Razorpay webhooks pointed at the existing origin until verified. Existing emailed links may still use the original PythonAnywhere URL.
6. If needed, roll back the Cloudflare deployment or restore prior build settings; the PythonAnywhere address remains usable. Do not switch the public production link before testing.

Cloudflare Functions requests count toward Workers quotas. No paid services are enabled by this code.

## Verification

Run locally:
- `python -m unittest tests.test_cloudflare_proxy`
- `node --test cloudflare-proxy/proxy.test.mjs`

"""Verify short-lived signatures from the fixed Cloudflare Pages proxy."""

import hashlib
import hmac
import re

ORIGIN = "https://jobspresso.pages.dev"
SIGNATURE_HEADER = "X-Jobspresso-Cloudflare-Signature"
MAX_AGE_SECONDS = 60
CLOCK_SKEW_SECONDS = 10


def valid_secret(secret):
    return isinstance(secret, str) and re.fullmatch(r"[a-f0-9]{64}", secret) is not None


def verify_signature(secret, signature, now):
    """Return whether the proxy signature is valid for the configured public origin."""
    if not valid_secret(secret) or not isinstance(signature, str):
        return False
    if re.fullmatch(r"[0-9]{1,12}\.[a-f0-9]{64}", signature) is None:
        return False
    timestamp, supplied = signature.split(".")
    age = now - int(timestamp)
    if age < -CLOCK_SKEW_SECONDS or age > MAX_AGE_SECONDS:
        return False
    message = f"{ORIGIN}|{timestamp}".encode("ascii")
    expected = hmac.new(secret.encode("ascii"), message, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, supplied)

import hashlib
import hmac
import unittest

from backend.cloudflare_proxy import ORIGIN, verify_signature


class CloudflareSignatureTests(unittest.TestCase):
    def setUp(self):
        self.secret = "a" * 64
        self.now = 1800000000

    def sign(self, timestamp):
        message = f"{ORIGIN}|{timestamp}".encode("ascii")
        digest = hmac.new(self.secret.encode("ascii"), message, hashlib.sha256).hexdigest()
        return f"{timestamp}.{digest}"

    def test_valid_signature(self):
        self.assertTrue(verify_signature(self.secret, self.sign(self.now), self.now))

    def test_reject_invalid_and_stale_signatures(self):
        signature = self.sign(self.now)
        self.assertFalse(verify_signature("b" * 64, signature, self.now))
        self.assertFalse(verify_signature("", signature, self.now))
        self.assertFalse(verify_signature(self.secret, self.sign(self.now - 61), self.now))
        self.assertFalse(verify_signature(self.secret, self.sign(self.now + 11), self.now))
        self.assertFalse(verify_signature(self.secret, "bad", self.now))


if __name__ == "__main__":
    unittest.main()

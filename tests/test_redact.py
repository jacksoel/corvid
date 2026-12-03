import unittest

from corvid import redact


class Redaction(unittest.TestCase):
    def test_pem_block(self):
        text = "key:\n-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----\n"
        out, n = redact.redact(text)
        self.assertIn("[REDACTED PRIVATE KEY]", out)
        self.assertNotIn("abc", out)
        self.assertEqual(n, 1)

    def test_github_token(self):
        out, n = redact.redact("token ghp_" + "a" * 36)
        self.assertNotIn("ghp_", out)
        self.assertEqual(n, 1)

    def test_key_value_secret(self):
        out, n = redact.redact('api_key = "supersecretvalue"')
        self.assertIn("[REDACTED]", out)
        self.assertNotIn("supersecretvalue", out)
        self.assertEqual(n, 1)

    def test_url_userinfo(self):
        out, _ = redact.redact("https://user:hunter2@example.com/x")
        self.assertNotIn("hunter2", out)

    def test_plain_text_untouched(self):
        text = "the searxng container listens on 127.0.0.1:8080"
        out, n = redact.redact(text)
        self.assertEqual(out, text)
        self.assertEqual(n, 0)

    def test_empty(self):
        self.assertEqual(redact.redact(""), ("", 0))


if __name__ == "__main__":
    unittest.main()

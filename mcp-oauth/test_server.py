"""Run: python3 -m unittest discover mcp-oauth"""
import os
import unittest

os.environ.update(PUBLIC_URL="https://mcp.example", GITEA_PUBLIC_URL="https://git.example",
                  MCP_INTERNAL_URL="http://mcp:8080", CLIENT_ID="cid",
                  ALLOWED_REDIRECT_URIS="https://claude.ai/api/mcp/auth_callback, https://claude.com/api/mcp/auth_callback")
import server  # noqa: E402


class RedirectTest(unittest.TestCase):
    def test_allowed(self):
        for uri in ["http://localhost:33418/callback", "http://127.0.0.1:51234/callback/U0OfHK4R5sou",
                    "http://[::1]:9000/oauth/callback", "http://127.0.0.1/callback",
                    "https://claude.ai/api/mcp/auth_callback", "https://claude.com/api/mcp/auth_callback"]:
            self.assertTrue(server.redirect_ok(uri), uri)

    def test_rejected(self):
        for uri in ["https://evil.example/cb", "http://evil.example/cb", "https://localhost/cb",
                    "http://localhost.evil.example/cb", "http://localhost@evil.example/cb",
                    "http://evil.example\\@localhost/cb", "http://localhost:1/a\\b", "http://user@localhost/cb",
                    "http://127.0.0.1/cb#x", "http://127.0.0.1/cb?next=https://evil.example",
                    "https://claude.ai/api/mcp/auth_callback/../x", "https://claude.com/api/mcp/auth_callback/", "javascript:alert(1)", "", None, ["x"]]:
            self.assertFalse(server.redirect_ok(uri), uri)


class StateTest(unittest.TestCase):
    def test_round_trip(self):
        token = server.sign_state("http://localhost:1/cb", "abc")
        self.assertEqual(server.open_state(token), ("http://localhost:1/cb", "abc"))

    def test_tampered(self):
        token = server.sign_state("http://localhost:1/cb", "abc")
        forged = server.b64(b'{"r":"https://evil.example/","s":null,"t":9999999999}') + "." + token.split(".")[1]
        self.assertIsNone(server.open_state(forged))
        self.assertIsNone(server.open_state(token[:-2] + "AA"))

    def test_expired(self):
        orig = server.time.time
        token = server.sign_state("http://localhost:1/cb", None)
        server.time.time = lambda: orig() + server.STATE_TTL + 1
        try:
            self.assertIsNone(server.open_state(token))
        finally:
            server.time.time = orig


if __name__ == "__main__":
    unittest.main()

"""OAuth front for gitea-mcp, so clients need only the MCP URL.

Gitea has no dynamic client registration. This service advertises itself as the
authorization server, answers /register with the one public Gitea OAuth app, and
relays /authorize and /token to Gitea through its own /callback. Gitea therefore
needs a single redirect URI whatever port or path a loopback client picks.
Tokens are plain Gitea tokens; gitea-mcp still validates them against Gitea.
Stdlib only.
"""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PUBLIC_URL = os.environ["PUBLIC_URL"].rstrip("/")
GITEA_PUBLIC_URL = os.environ["GITEA_PUBLIC_URL"].rstrip("/")
GITEA_INTERNAL_URL = os.environ.get("GITEA_INTERNAL_URL", GITEA_PUBLIC_URL).rstrip("/")
MCP_INTERNAL_URL = os.environ["MCP_INTERNAL_URL"].rstrip("/")
CLIENT_ID = os.environ["CLIENT_ID"]
# Non-loopback redirect URIs clients may use, matched exactly.
ALLOWED_REDIRECT_URIS = {u.strip() for u in os.environ.get("ALLOWED_REDIRECT_URIS", "").split(",") if u.strip()}
CALLBACK = PUBLIC_URL + "/callback"
KEY = secrets.token_bytes(32)  # a restart only breaks sign-ins in progress; clients retry
STATE_TTL = 600
MAX_BODY = 64 * 1024
LOOPBACK_NETLOC = re.compile(r"(localhost|127\.0\.0\.1|\[::1\])(:\d{1,5})?")
SAFE_PATH = re.compile(r"/[A-Za-z0-9._~!$&'()*+,;=:@%/-]*")


def redirect_ok(uri):
    """Exact allowlist, or any port and path on loopback (RFC 8252 §7.3).

    Strict character checks keep this from becoming an open redirector through
    URLs that Python and browsers parse differently (e.g. backslashes, userinfo).
    """
    if not isinstance(uri, str):
        return False
    if uri in ALLOWED_REDIRECT_URIS:
        return True
    try:
        u = urllib.parse.urlsplit(uri)
    except ValueError:
        return False
    return (u.scheme == "http" and LOOPBACK_NETLOC.fullmatch(u.netloc) is not None
            and SAFE_PATH.fullmatch(u.path) is not None and not u.query and not u.fragment
            and "#" not in uri)


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def sign_state(redirect_uri, state):
    body = b64(json.dumps({"r": redirect_uri, "s": state, "t": int(time.time())}).encode())
    return body + "." + b64(hmac.new(KEY, body.encode(), hashlib.sha256).digest())


def open_state(token):
    """Return (redirect_uri, client_state) or None if forged, expired or not allowed."""
    body, _, sig = (token or "").partition(".")
    if not hmac.compare_digest(sig, b64(hmac.new(KEY, body.encode(), hashlib.sha256).digest())):
        return None
    data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    if time.time() - data["t"] > STATE_TTL or not redirect_ok(data["r"]):
        return None
    return data["r"], data["s"]


def with_query(uri, params):
    return uri + ("&" if urllib.parse.urlsplit(uri).query else "?") + urllib.parse.urlencode(params)


def metadata():
    return {
        "issuer": PUBLIC_URL,
        "authorization_endpoint": PUBLIC_URL + "/authorize",
        "token_endpoint": PUBLIC_URL + "/token",
        "registration_endpoint": PUBLIC_URL + "/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
    }


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        # Drop query strings: they carry codes and state.
        print(f'{self.address_string()} "{self.command} {urllib.parse.urlsplit(self.path).path}" {args[1] if len(args) > 1 else ""}', flush=True)

    def send(self, status, body=b"", ctype="application/json", headers=()):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
            ctype = "text/plain; charset=utf-8"
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def redirect(self, location):
        self.send(302, "", headers=[("Location", location)])

    def read_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise ValueError("body too large")
        return self.rfile.read(n)

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        q = dict(urllib.parse.parse_qsl(url.query))
        if url.path in ("/.well-known/oauth-authorization-server", "/.well-known/oauth-authorization-server/mcp"):
            return self.send(200, metadata())
        if url.path.startswith("/.well-known/oauth-protected-resource"):
            return self.protected_resource(url.path)
        if url.path == "/authorize":
            return self.authorize(q)
        if url.path == "/callback":
            return self.callback(q)
        self.send(404, {"error": "not_found"})

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        try:
            body = self.read_body()
        except ValueError:
            return self.send(413, {"error": "invalid_request"})
        if path == "/register":
            return self.register(body)
        if path == "/token":
            return self.token(body)
        self.send(404, {"error": "not_found"})

    def protected_resource(self, path):
        # Keep gitea-mcp's resource and scopes; only point clients at this server.
        try:
            with urllib.request.urlopen(MCP_INTERNAL_URL + path, timeout=10) as r:
                doc = json.load(r)
        except (urllib.error.URLError, ValueError):
            return self.send(502, {"error": "upstream_unavailable"})
        doc["authorization_servers"] = [PUBLIC_URL]
        self.send(200, doc)

    def register(self, body):
        try:
            req = json.loads(body or b"{}")
            uris = req.get("redirect_uris")
        except (ValueError, AttributeError):
            return self.send(400, {"error": "invalid_client_metadata"})
        if not isinstance(uris, list) or not uris or not all(redirect_ok(u) for u in uris):
            return self.send(400, {"error": "invalid_redirect_uri",
                                   "error_description": "redirect_uris must be loopback or an allowed callback"})
        self.send(201, {
            "client_id": CLIENT_ID,
            "client_id_issued_at": int(time.time()),
            "client_name": req.get("client_name") if isinstance(req.get("client_name"), str) else None,
            "redirect_uris": uris,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        })

    def authorize(self, q):
        redirect_uri = q.get("redirect_uri", "")
        if not redirect_ok(redirect_uri):
            return self.send(400, "redirect_uri is not allowed")
        if q.get("response_type") != "code" or not q.get("code_challenge") or q.get("code_challenge_method") != "S256":
            return self.redirect(with_query(redirect_uri, {
                "error": "invalid_request", "error_description": "PKCE S256 is required",
                **({"state": q["state"]} if "state" in q else {})}))
        q["redirect_uri"] = CALLBACK
        q["state"] = sign_state(redirect_uri, q.get("state"))
        self.redirect(GITEA_PUBLIC_URL + "/login/oauth/authorize?" + urllib.parse.urlencode(q))

    def callback(self, q):
        try:
            opened = open_state(q.get("state"))
        except (ValueError, KeyError, TypeError):
            opened = None
        if not opened:
            return self.send(400, "invalid or expired state; start the sign-in again")
        redirect_uri, state = opened
        out = {k: q[k] for k in ("code", "error", "error_description") if k in q}
        if state is not None:
            out["state"] = state
        self.redirect(with_query(redirect_uri, out))

    def token(self, body):
        form = dict(urllib.parse.parse_qsl(body.decode("utf-8", "replace")))
        if form.get("grant_type") == "authorization_code":
            # Gitea saw /callback as the redirect URI, so the exchange must name it too.
            if "redirect_uri" in form and not redirect_ok(form["redirect_uri"]):
                return self.send(400, {"error": "invalid_grant"})
            form["redirect_uri"] = CALLBACK
        headers = {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}
        if self.headers.get("Authorization"):
            headers["Authorization"] = self.headers["Authorization"]
        req = urllib.request.Request(GITEA_INTERNAL_URL + "/login/oauth/access_token",
                                     data=urllib.parse.urlencode(form).encode(), headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                status, data, ctype = r.status, r.read(), r.headers.get("Content-Type", "application/json")
        except urllib.error.HTTPError as e:
            status, data, ctype = e.code, e.read(), e.headers.get("Content-Type", "application/json")
        except urllib.error.URLError:
            return self.send(502, {"error": "temporarily_unavailable"})
        self.send(status, data, ctype)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    print(f"mcp-oauth listening on :{port}", flush=True)
    ThreadingHTTPServer(("", port), Handler).serve_forever()

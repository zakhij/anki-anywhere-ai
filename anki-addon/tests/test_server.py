"""Tests for the MCP/OAuth server, run with plain `python -m unittest` (no Anki needed)."""

import base64
import hashlib
import http.client
import json
import os
import re
import secrets
import shutil
import sys
import tempfile
import unittest
from urllib.parse import parse_qs, urlencode, urlparse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "claude_connector"))
import anki_bridge  # noqa: E402
import server  # noqa: E402

CALLBACK = "https://claude.ai/api/mcp/auth_callback"
HOST = "test-machine.tail1234.ts.net"


class FakeBridge:
    """Stands in for AnkiBridge: every tool returns its name and arguments."""

    def anki_ready(self):
        return True

    def __getattr__(self, name):
        if name.startswith("tool_"):
            return lambda **kw: {"tool": name[5:], "args": kw}
        raise AttributeError(name)


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.srv = server.ConnectorServer(FakeBridge(), os.path.join(self.dir, "user_files", "state.json"), 0)
        self.srv.start()
        self.port = self.srv.httpd.server_address[1]

    def tearDown(self):
        self.srv.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    # ---- helpers
    def conn(self):
        return http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)

    def req(self, method, path, body=None, headers=None, conn=None, host=HOST):
        c = conn or self.conn()
        h = {"Host": host}
        h.update(headers or {})
        if isinstance(body, dict):
            body, h["Content-Type"] = json.dumps(body), "application/json"
        c.request(method, path, body, h)
        r = c.getresponse()
        out = r.status, dict(r.getheaders()), r.read()
        if conn is None:
            c.close()
        return out

    def form(self, path, data, conn=None):
        return self.req("POST", path, urlencode(data), {"Content-Type": "application/x-www-form-urlencoded"}, conn)

    def register(self, *uris, **meta):
        return self.req("POST", "/register", {"redirect_uris": list(uris), "token_endpoint_auth_method": "none", **meta})

    def ask(self, cid, uri, **changes):
        q = {"client_id": cid, "redirect_uri": uri, "response_type": "code", "code_challenge": "x" * 43,
             "code_challenge_method": "S256", **changes}
        st, hd, page = self.req("GET", "/authorize?" + urlencode({k: v for k, v in q.items() if v}))
        return st, hd, page.decode()

    def login(self, callback=CALLBACK):
        st, _, b = self.register(callback)
        self.assertIn(st, (200, 201))
        cid = json.loads(b)["client_id"]
        verifier = secrets.token_urlsafe(40)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        q = {"client_id": cid, "redirect_uri": callback, "response_type": "code", "code_challenge": challenge,
             "code_challenge_method": "S256", "state": "s1"}
        st, _, page = self.req("GET", "/authorize?" + urlencode(q))
        self.assertEqual(st, 200)
        req_id = re.search(rb'name="req" value="([^"]+)"', page).group(1).decode()
        st, _, _ = self.form("/login", {"req": req_id, "passphrase": "wrong"})
        self.assertEqual(st, 401)
        st, hd, _ = self.form("/login", {"req": req_id, "passphrase": self.srv.state.data["passphrase"]})
        self.assertEqual(st, 302)
        loc = urlparse(hd["Location"])
        self.assertEqual(loc.scheme + "://" + loc.netloc + loc.path, callback)
        qs = parse_qs(loc.query)
        self.assertEqual(qs["state"], ["s1"])
        st, _, b = self.form("/token", {"grant_type": "authorization_code", "code": qs["code"][0],
                                        "code_verifier": verifier, "client_id": cid, "redirect_uri": callback})
        self.assertEqual(st, 200)
        return cid, json.loads(b)

    def rpc(self, token, method, params=None, conn=None):
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
        return self.req("POST", "/mcp", body, {"Authorization": "Bearer " + token}, conn)

    # ---- tests
    def test_health_and_metadata(self):
        st, _, b = self.req("GET", "/health")
        self.assertEqual((st, json.loads(b)["anki"]), (200, True))
        st, _, b = self.req("GET", "/.well-known/oauth-protected-resource/mcp")
        self.assertEqual(json.loads(b)["resource"], "https://%s/mcp" % HOST)
        st, _, b = self.req("GET", "/.well-known/oauth-authorization-server")
        self.assertEqual(json.loads(b)["issuer"], "https://" + HOST)

    def test_foreign_host_rejected(self):
        st, _, _ = self.req("GET", "/health", host="evil.example.com")
        self.assertEqual(st, 421)

    def test_other_apps_can_connect(self):
        for uri in ("https://chatgpt.com/connector/oauth/abc", "http://localhost:33418/callback",
                    "http://127.0.0.1:5000/", "http://[::1]:5000/cb", "cursor://anysphere.cursor-mcp/oauth/callback"):
            with self.subTest(uri):
                self.srv.failures.clear()  # login() also tries a wrong passphrase
                _, tok = self.login(uri)
                self.assertEqual(self.rpc(tok["access_token"], "tools/list")[0], 200)

    def test_unsafe_return_addresses_are_refused(self):
        for uri in ("http://example.com/cb", "http://localhost.evil.example/cb", "https://claude.ai@evil.example/cb",
                    "javascript://x/%0aalert(1)", "data://x/y", "file:///etc/passwd", "https://", "https:evil", "/cb", "",
                    "https://a.example/cb\r\nSet-Cookie: x=1", "https://a.example/ cb", "https://a.example/cb#x",
                    "https://a.example\\@b.example/", "https://\u0430pple.com/cb", "https://a.example:port/",
                    "https://a.example/" + "x" * 500, None, 5, ["https://a.example/"]):
            with self.subTest(uri):
                self.assertEqual(self.register(uri)[0], 400)
                self.assertEqual(self.register(CALLBACK, uri)[0], 400)
        self.assertEqual(self.register()[0], 400)
        self.assertEqual(self.req("POST", "/register", b"[]")[0], 400)
        self.assertEqual(self.req("POST", "/register", {"redirect_uris": CALLBACK})[0], 400)

    def test_only_the_registered_address_gets_the_code(self):
        cid = json.loads(self.register("https://app.example/cb")[2])["client_id"]
        for uri in ("https://app.example/cb2", "https://evil.example/cb", "http://localhost:1/cb", "https://app.example:8443/cb"):
            self.assertEqual(self.ask(cid, uri)[0], 400)
        cid = json.loads(self.register("http://localhost:1000/cb")[2])["client_id"]
        self.assertEqual(self.ask(cid, "http://localhost:2000/cb")[0], 200)  # apps take a free port
        for uri in ("http://localhost:2000/other", "http://127.0.0.1:2000/cb", "https://localhost:2000/cb"):
            self.assertEqual(self.ask(cid, uri)[0], 400)

    def test_login_page_says_who_asks(self):
        cid = json.loads(self.register("https://evil.example/cb", client_name="Claude</b><script>\u202e\n x")[2])["client_id"]
        st, hd, page = self.ask(cid, "https://evil.example/cb")
        self.assertIn("calls itself <b>Claude&lt;/b&gt;&lt;script&gt; x</b>", page)
        self.assertIn("Access goes to <b>evil.example</b>", page)
        self.assertEqual(hd["X-Frame-Options"], "DENY")
        req_id = re.search(r'name="req" value="([^"]+)"', page).group(1)
        st, _, again = self.form("/login", {"req": req_id, "passphrase": "wrong"})
        self.assertEqual(st, 401)
        self.assertIn("evil.example", again.decode())  # still there after a typo
        cid = json.loads(self.register(CALLBACK, client_name="x")[2])["client_id"]
        self.assertIn("<b>Claude</b> wants to access", self.ask(cid, CALLBACK)[2])
        cid = json.loads(self.register("cursor://x/cb")[2])["client_id"]
        page = self.ask(cid, "cursor://x/cb")[2]
        self.assertIn("gives no name", page)
        self.assertIn("<b>cursor://</b>", page)

    def test_incomplete_request_is_not_sent_on_to_an_unapproved_address(self):
        for uri, status in (("https://evil.example/cb", 400), ("http://localhost:1/cb", 302), (CALLBACK, 302)):
            cid = json.loads(self.register(uri)[2])["client_id"]
            self.assertEqual(self.ask(cid, uri, code_challenge=None)[0], status)

    def test_return_address_with_a_query(self):
        self.assertEqual(server.redirect_with("https://a.example/cb?x=1", {"code": "c", "state": None}),
                         "https://a.example/cb?x=1&code=c")

    def test_strangers_cannot_push_out_a_connected_app(self):
        cid, tok = self.login()
        self.srv.state.data["clients"][cid]["client_id_issued_at"] = 1  # by far the oldest
        for i in range(server.MAX_CLIENTS + 5):
            self.assertEqual(self.register("https://evil.example/%d" % i)[0], 201)
        self.assertEqual(len(self.srv.state.data["clients"]), server.MAX_CLIENTS + 1)
        st, _, _ = self.form("/token", {"grant_type": "refresh_token", "refresh_token": tok["refresh_token"], "client_id": cid})
        self.assertEqual(st, 200)

    def test_mcp_requires_token(self):
        st, hd, _ = self.req("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        self.assertEqual(st, 401)
        self.assertIn("resource_metadata", hd["WWW-Authenticate"])

    def test_connection_survives_error_response(self):
        # Regression: an error answered before reading the body used to corrupt the kept-alive connection.
        c = self.conn()
        for _ in range(3):
            st, _, _ = self.req("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, conn=c)
            self.assertEqual(st, 401)
            st, _, _ = self.req("POST", "/does-not-exist", {"x": 1}, conn=c)
            self.assertEqual(st, 404)
        st, _, _ = self.req("GET", "/health", conn=c)
        self.assertEqual(st, 200)

    def test_full_flow_tools_and_refresh(self):
        cid, tok = self.login()
        st, _, b = self.rpc(tok["access_token"], "initialize", {"protocolVersion": "2025-06-18"})
        self.assertEqual(json.loads(b)["result"]["protocolVersion"], "2025-06-18")
        st, _, b = self.rpc(tok["access_token"], "tools/list")
        names = [t["name"] for t in json.loads(b)["result"]["tools"]]
        self.assertEqual(len(names), len(set(names)))
        for n in names:  # every advertised tool must exist in the real bridge
            self.assertTrue(hasattr(anki_bridge.AnkiBridge, "tool_" + n), n)
        st, _, b = self.rpc(tok["access_token"], "tools/call", {"name": "search_cards", "arguments": {"query": "x"}})
        res = json.loads(b)["result"]
        self.assertEqual(res["structuredContent"], {"tool": "search_cards", "args": {"query": "x"}})
        self.assertFalse(res["isError"])
        st, _, b = self.rpc(tok["access_token"], "tools/call", {"name": "format_disk", "arguments": {}})
        self.assertIn("error", json.loads(b))
        # refresh token rotation: the old refresh token stops working
        st, _, b = self.form("/token", {"grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
                                        "client_id": cid})
        self.assertEqual(st, 200)
        new = json.loads(b)
        st, _, _ = self.form("/token", {"grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
                                        "client_id": cid})
        self.assertEqual(st, 400)
        st, _, _ = self.rpc(new["access_token"], "ping")
        self.assertEqual(st, 200)

    def test_new_passphrase_signs_everyone_out(self):
        _, tok = self.login()
        self.srv.state.reset_passphrase()
        st, _, _ = self.rpc(tok["access_token"], "ping")
        self.assertEqual(st, 401)

    @unittest.skipIf(os.name == "nt", "POSIX file modes only")
    def test_state_file_private(self):
        mode = os.stat(self.srv.state.path).st_mode & 0o777
        self.assertEqual(mode, 0o600)

    def test_state_survives_restart(self):
        _, tok = self.login()
        self.srv.stop()
        self.srv = server.ConnectorServer(FakeBridge(), self.srv.state.path, 0)
        self.srv.start()
        self.port = self.srv.httpd.server_address[1]
        st, _, _ = self.rpc(tok["access_token"], "ping")
        self.assertEqual(st, 200)


class TextTest(unittest.TestCase):
    def test_html_to_text(self):
        t = anki_bridge.html_to_text("<div>Hallo&nbsp;<b>Welt</b></div><ul><li>a</li><li>b</li></ul>[sound:x.mp3]<img src=y>")
        self.assertEqual([x for x in t.splitlines() if x], ["Hallo Welt", "• a", "• b", "[image]"])

    def test_split_back(self):
        self.assertEqual(anki_bridge.split_back("front<hr id=answer>back"), "back")


if __name__ == "__main__":
    unittest.main()

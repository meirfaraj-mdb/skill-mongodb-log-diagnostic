"""Keep-alive Digest session and retries, against a local HTTPS server."""
import http.server
import json
import shutil
import ssl
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request

from agent import atlas_http


class FakeAtlas(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    connections, seen, script, nonce, close_after = 0, [], [], "n1", False

    def setup(self):
        type(self).connections += 1
        super().setup()

    def log_message(self, *args):
        pass

    def do_GET(self):
        auth = self.headers.get("Authorization") or ""
        type(self).seen.append((self.path, bool(auth)))
        headers, body = {}, b"{}"
        if f'nonce="{self.nonce}"' not in auth or 'username="pub"' not in auth:
            status = 401
            headers["WWW-Authenticate"] = f'Digest realm="MMS", domain="", nonce="{self.nonce}", algorithm=MD5, qop="auth"'
        elif self.script:
            status, headers = type(self).script.pop(0)
        else:
            status, body = 200, json.dumps({"path": self.path}).encode()
        self.send_response(status)
        for name, value in {**headers, "Content-Length": str(len(body))}.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)
        if self.close_after:  # the server drops the idle connection without announcing it
            self.close_connection = True


@unittest.skipUnless(shutil.which("openssl"), "openssl is needed for the test certificate")
class SessionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cert, key = Path(cls.tmp.name, "c.pem"), Path(cls.tmp.name, "k.pem")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=localhost",
                        "-addext", "subjectAltName=DNS:localhost", "-keyout", str(key), "-out", str(cert)],
                       check=True, capture_output=True)
        cls.server = http.server.ThreadingHTTPServer(("localhost", 0), FakeAtlas)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        cls.server.socket = context.wrap_socket(cls.server.socket, server_side=True)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = f"https://localhost:{cls.server.server_port}"
        trusted = ssl.create_default_context(cafile=str(cert))
        cls.trust = patch("ssl._create_default_https_context", lambda *a, **k: trusted)
        cls.trust.start()

    @classmethod
    def tearDownClass(cls):
        cls.trust.stop()
        cls.server.shutdown()
        cls.server.server_close()
        cls.tmp.cleanup()

    def setUp(self):
        FakeAtlas.connections, FakeAtlas.seen, FakeAtlas.script = 0, [], []
        FakeAtlas.nonce, FakeAtlas.close_after = "n1", False
        for patcher in (patch.object(atlas_http, "getproxies", lambda: {}), patch.object(atlas_http, "_pause", atlas_http._Pause())):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.session = atlas_http.Session([self.base], "pub", "secret")
        self.addCleanup(self.session.close)

    def get(self, path="/x?m=A&m=B", **config):
        return atlas_http.get_json(self.session, Request(self.base + path, headers={"Accept": "application/json"}), config)

    def test_one_connection_and_one_challenge_for_many_calls(self):
        for n in range(5):
            self.assertEqual(self.get(f"/a?m={n}"), {"path": f"/a?m={n}"})
        self.assertEqual(FakeAtlas.connections, 1)
        self.assertEqual([auth for _, auth in FakeAtlas.seen], [False] + [True] * 5)

    def test_expired_nonce_is_renewed(self):
        self.get()
        FakeAtlas.nonce = "n2"
        self.assertEqual(self.get("/later"), {"path": "/later"})
        self.assertEqual(FakeAtlas.connections, 1)

    def test_dropped_idle_connection_is_opened_again(self):
        self.get()
        FakeAtlas.close_after = True
        for n in range(3):
            self.assertEqual(self.get(f"/{n}"), {"path": f"/{n}"})

    def test_wrong_key_raises_401_once(self):
        self.session = atlas_http.Session([self.base], "other", "secret")
        with self.assertRaises(HTTPError) as caught:
            self.get()
        self.assertEqual((caught.exception.code, len(FakeAtlas.seen)), (401, 2))

    def test_429_waits_and_every_metric_is_kept(self):
        FakeAtlas.script = [(429, {"Retry-After": "7"}), (429, {})]
        with patch.object(atlas_http._Pause, "extend", autospec=True) as extend:
            self.assertEqual(self.get("/m"), {"path": "/m"})
        self.assertEqual([call.args[1] for call in extend.call_args_list], [7.0, 10])

    def test_429_gives_up_in_the_end(self):
        FakeAtlas.script = [(429, {})] * 20
        with patch.object(atlas_http._Pause, "extend"), patch("time.sleep"), self.assertRaises(HTTPError) as caught:
            self.get(max_retries=1)
        self.assertEqual((caught.exception.code, 20 - len(FakeAtlas.script)), (429, atlas_http.MAX_THROTTLED))

    def test_5xx_is_retried_and_404_is_not(self):
        FakeAtlas.script = [(503, {})]
        with patch("time.sleep"):
            self.assertEqual(self.get("/ok"), {"path": "/ok"})
        FakeAtlas.script, FakeAtlas.seen = [(404, {})], []
        with self.assertRaises(HTTPError):
            self.get()
        self.assertEqual(len(FakeAtlas.seen), 1)

    def test_a_pause_holds_the_other_threads(self):
        now, slept = [100.0], []
        with patch("time.monotonic", lambda: now[0]), \
                patch("time.sleep", lambda s: (slept.append(s), now.__setitem__(0, now[0] + s))):
            atlas_http._pause.extend(12)
            atlas_http._pause.wait()
        self.assertGreaterEqual(sum(slept), 12)


if __name__ == "__main__":
    unittest.main()

"""The local HTTP shop the network journeys run against: pages, JSON APIs and limit cases."""

import gzip
import itertools
import json
import pathlib
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

FIXTURE = pathlib.Path(__file__).parent / "web_fixture"

COOKIE = "sid=c00kie-9b2e7a"
TICKET = "s3cret-ticket-4f1d"
SECRET_KEY = 'escaped-"key'
SECRET_VALUE = 'pässword-\\quoted'
SECRET_NUMBER = 763917452


class _Shop(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        route = urlsplit(self.path).path
        if route == "/network.html":
            self._send(200, "text/html", (FIXTURE / "network.html").read_bytes())
        elif route == "/api/orders":
            self._send_json(200, {"n": next(self.server.orders), "items": ["tea", "milk", "rice"]})
        elif route == "/api/fail":
            self._send_json(500, {"error": "boom"})
        elif route == "/api/legacy":
            self._send(200, "application/json; charset=iso-8859-1", '{"name": "café"}'.encode("iso-8859-1"))
        elif route == "/api/ordered/held":
            self.server.held.set()
            self.server.release.wait(10)
            self._send_json(200, {"kind": "held"})
        elif route == "/api/ordered/fast":
            self.server.held.wait(5)
            self._send_json(200, {"kind": "fast"})
        elif route == "/api/ordered/fresh":
            self._send_json(200, {"kind": "fresh"})
        elif route == "/api/tab":
            self._send_json(200, {"tab": urlsplit(self.path).query})
        elif route == "/api/release":
            self.server.release.set()
            self._send_json(200, {})
        elif route == "/api/deep/orders":
            self._send_json(200, {"query": urlsplit(self.path).query})
        elif route in (
            "/api/large", "/api/no-length", "/api/compressed", "/api/stream",
            "/api/gzip-json", "/api/br-json", "/api/chunked-json", "/api/binary",
        ):
            self._send_limited(route)
        elif route == "/api/null":
            self._send_json(200, None)
        elif route == "/api/private":
            self._send_json(200, {"data": [{SECRET_KEY: SECRET_VALUE}, SECRET_NUMBER]})
        elif route == "/api/slow":
            threading.Event().wait(0.5)
            self._send_json(200, {"n": 0, "items": []})
        else:
            self._send(404, "text/plain", b"")

    def _send_limited(self, route):
        if route == "/api/large":
            self._send(200, "text/plain", b"x" * 1_000_001)
        elif route == "/api/no-length":
            self._send(200, "text/plain", b"small", length=False)
        elif route == "/api/compressed":
            self._send(200, "text/plain", gzip.compress(b"x" * 1_000_001), encoding="gzip")
        elif route == "/api/gzip-json":
            self._send(200, "application/json", gzip.compress(b'{"n":1}'), encoding="gzip")
        elif route == "/api/br-json":
            # Brotli-encoded {"n":1}, without an optional encoder dependency.
            self._send(200, "application/json", bytes.fromhex("0b03807b226e223a317d03"), encoding="br")
        elif route == "/api/chunked-json":
            # HTTP/1.0 has no chunked encoding, so a browser would keep the chunk framing.
            self.protocol_version = "HTTP/1.1"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b'7\r\n{"n":1}\r\n0\r\n\r\n')
        elif route == "/api/binary":
            self._send(200, 'application/octet-stream; name="dump.json"', b"null")
        elif route == "/api/stream":
            self._send(200, "text/event-stream", b"data: ready\n\n", length=False)
            self.server.release.wait(10)

    def _send_json(self, status, body):
        self._send(status, "application/json", json.dumps(body).encode())

    def _send(self, status, content_type, body, *, length=True, encoding=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if length:
            self.send_header("Content-Length", str(len(body)))
        if encoding:
            self.send_header("Content-Encoding", encoding)
        self.send_header("Set-Cookie", COOKIE)
        self.end_headers()
        self.wfile.write(body)


@contextmanager
def serve_shop():
    """Serve the shop on a free port and yield its base URL."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Shop)
    server.orders = itertools.count(1)
    server.held = threading.Event()
    server.release = threading.Event()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.release.set()
        server.shutdown()
        server.server_close()
        thread.join()

"""The local HTTP shop the network journeys run against: pages, JSON APIs, server-sent events and limit cases."""

import gzip
import itertools
import json
import pathlib
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

FIXTURE = pathlib.Path(__file__).parent / "web_fixture"

COOKIE = "sid=c00kie-9b2e7a"
TICKET = "s3cret-ticket-4f1d"
SECRET_KEY = 'escaped-"key'
SECRET_VALUE = 'pässword-\\quoted'
SECRET_NUMBER = 763917452
PROFILE_ETAG = '"profile-v1"'
_DATED = {"Last-Modified": "Wed, 23 Dec 2026 00:00:00 GMT"}
# The headers that name the version of each profile, on its 200 and on the 304 to a request that names it.
PROFILE_VALIDATORS = {
    "/api/profile": ({"ETag": PROFILE_ETAG}, {"ETag": PROFILE_ETAG}),
    "/api/profile/weak": ({"ETag": f"W/{PROFILE_ETAG}"}, {"ETag": PROFILE_ETAG}),
    "/api/profile/unnamed": ({"ETag": PROFILE_ETAG}, {}),
    "/api/profile/dated": (_DATED, _DATED),
}
_FIXED_JSON = {"/api/fail": (500, {"error": "boom"}), "/api/ordered/fresh": (200, {"kind": "fresh"}), "/api/null": (200, None)}


class _Shop(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        route = urlsplit(self.path).path
        if route in ("/network.html", "/events.html", "/named-events.html", "/api/events", "/api/named", "/api/press", "/api/chatty"):
            self._send_page_or_updates(route)
        elif route == "/api/orders":
            self._send_json(200, {"n": next(self.server.orders), "items": ["tea", "milk", "rice"]})
        elif route in _FIXED_JSON:
            self._send_json(*_FIXED_JSON[route])
        elif route == "/api/legacy":
            self._send(200, "application/json; charset=iso-8859-1", '{"name": "café"}'.encode("iso-8859-1"))
        elif route == "/api/ordered/held":
            self.server.held.set()
            self.server.release.wait(10)
            self._send_json(200, {"kind": "held"})
        elif route == "/api/ordered/fast":
            self.server.held.wait(5)
            self._send_json(200, {"kind": "fast"})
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
        elif route in PROFILE_VALIDATORS:
            self._send_revalidated(route)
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

    def _send_page_or_updates(self, route):
        if route == "/api/events":
            self._send_events()
        elif route == "/api/named":
            self._send_named_event()
        elif route == "/api/chatty":
            self._send_chatty_events()
        elif route == "/api/press":
            self.server.pressed.set()
            if "late" in parse_qs(urlsplit(self.path).query):
                # The response finishes only after the stream has sent every event.
                self.server.sent.wait(10)
            self._send_json(200, {})
        else:
            self._send(200, "text/html", (FIXTURE / route.lstrip("/")).read_bytes())

    def _send_events(self):
        # EventSource needs HTTP/1.1 to keep the stream open between events.
        self.protocol_version = "HTTP/1.1"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        events = [
            (None, {"n": 0, "kind": "hello"}),
            ("order", {"n": 1, "kind": "progress"}),
            (None, {"n": 2, "kind": "progress"}),
            (None, {"n": 3, "kind": "done"}),
        ]
        for index, (name, data) in enumerate(events):
            if index == 1:
                self.server.pressed.wait(10)
            head = f"event: {name}\n" if name else ""
            self.wfile.write(f"{head}id: {data['n']}\ndata: {json.dumps(data)}\n\n".encode())
            self.wfile.flush()
        self.server.sent.set()
        self.server.release.wait(10)

    def _send_chatty_events(self):
        # More events than a buffer holds, sent at once.
        self.protocol_version = "HTTP/1.1"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write("".join(f"data: {json.dumps({'n': n})}\n\n" for n in range(1, 251)).encode())
        self.wfile.flush()
        self.server.release.wait(10)

    def _send_named_event(self):
        # One event with the query's name and data; `data:` with nothing after it is a valid empty event.
        # Without data in the query the stream is a 404, so the browser fails the connection.
        query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
        if "data" not in query:
            self._send(404, "text/plain", b"")
            return
        self.protocol_version = "HTTP/1.1"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(f"event: {query['name'][0]}\ndata: {query['data'][0]}\n\n".encode())
        self.wfile.flush()
        self.server.release.wait(10)

    def _send_revalidated(self, route):
        # no-cache makes a browser that keeps the response ask again each time; a 304 tells it to use what it kept.
        # Chrome revalidates only over HTTP/1.1. No profile changes, so any validator a browser sends is the current one.
        self.protocol_version, self.close_connection = "HTTP/1.1", True
        first, revalidated = PROFILE_VALIDATORS[route]
        asked = self.headers.get("If-None-Match") or self.headers.get("If-Modified-Since")
        body = b"" if asked else json.dumps({"name": "ravi"}).encode()
        self.send_response(304 if asked else 200)
        if not asked:
            self.send_header("Content-Type", "application/json")
        for name, value in (revalidated if asked else first).items():
            self.send_header(name, value)
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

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
    server.pressed = threading.Event()
    server.sent = threading.Event()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.release.set()
        server.shutdown()
        server.server_close()
        thread.join()

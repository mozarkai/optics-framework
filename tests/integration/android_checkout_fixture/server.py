"""Local checkout fixture. Its banner is independent of the order response."""
import argparse
import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event
from time import sleep, time
from urllib.parse import parse_qs, urlsplit

CHECKOUT = Path(__file__).with_name("checkout.html").read_bytes()
CHECKOUT_TOKEN = "checkout.synthetic-12345"


class CheckoutHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if urlsplit(self.path).path == "/":
            self.send_payload(HTTPStatus.OK, CHECKOUT, "text/html; charset=utf-8")
        else:
            self.send_payload(HTTPStatus.NO_CONTENT, b"")

    def do_POST(self):
        url = urlsplit(self.path)
        if url.path != "/api/orders":
            self.send_payload(HTTPStatus.NOT_FOUND, b"")
            return
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        run = parse_qs(url.query)["run"][0]
        kind = request["kind"]
        self.record("request", run=run, kind=kind, body=request)
        status, result = self.order(run, kind)
        data = b"" if result is None else json.dumps(result).encode()
        self.send_payload(status, data, "application/json", order=True)
        self.record("response", run=run, kind=kind, status=status, body=result)

    def order(self, run, kind):
        if kind == "stale":
            if not self.server.fresh.setdefault(run, Event()).wait(15):
                return HTTPStatus.GATEWAY_TIMEOUT, {"accepted": False}
            return HTTPStatus.OK, {"accepted": False, "decision": "old request"}
        if kind == "missing":
            return HTTPStatus.NO_CONTENT, None
        if kind == "rejected":
            return HTTPStatus.CONFLICT, {
                "accepted": False, "decision": "stock rejected",
                "access_token": CHECKOUT_TOKEN,
            }
        self.server.fresh.setdefault(run, Event()).set()
        sleep(4 if kind == "delayed" else 0.65)
        return HTTPStatus.OK, {"accepted": True, "decision": "order accepted"}

    def send_payload(self, status, body, content_type=None, *, order=False):
        self.send_response(status)
        if content_type:
            self.send_header("Content-Type", content_type)
        if order:
            self.send_header("Set-Cookie", "checkout_session=fixture.cookie-12345; HttpOnly")
        if status != HTTPStatus.NO_CONTENT:
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    @staticmethod
    def record(event, **fields):
        print(json.dumps({"time": time(), "event": event, **fields}), flush=True)


class CheckoutServer(ThreadingHTTPServer):
    def __init__(self, address):
        super().__init__(address, CheckoutHandler)
        self.fresh = {}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8762)
    args = parser.parse_args()
    with CheckoutServer((args.host, args.port)) as server:
        server.serve_forever()

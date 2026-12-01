import functools
import http.server
import pathlib
import threading

import pytest

FIXTURE = pathlib.Path(__file__).parent / "web_fixture"


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


@pytest.fixture
def site():
    """A quiet HTTP server serving ``web_fixture`` on a free local port."""
    handler = functools.partial(_QuietHandler, directory=str(FIXTURE))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()

import json
import os
import signal
import subprocess
import sys

import pytest

pytest.importorskip("fastmcp")

INITIALIZE = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}}}


@pytest.mark.parametrize("stop, code", [(signal.SIGTERM, 0), (signal.SIGINT, 130)], ids=["SIGTERM", "SIGINT"])
def test_a_stdio_server_stops_on_a_signal_while_its_client_holds_stdin_open(stop, code):
    server = subprocess.Popen(
        [sys.executable, "-m", "optics_framework.helper.cli", "mcp"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        env={**os.environ, "OPTICS_NO_UPDATE_CHECK": "1"},
    )
    try:
        server.stdin.write((json.dumps(INITIALIZE) + "\n").encode())
        server.stdin.flush()
        assert b'"id":1' in server.stdout.readline()
        server.send_signal(stop)
        assert server.wait(timeout=10) == code
    finally:
        server.kill()
        server.wait()

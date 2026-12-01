"""The SDK and suite runner check actual fetch responses and open event streams."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

pytest.importorskip("playwright")

from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.helper.execute import run_project  # noqa: E402
from optics_framework.optics import Optics  # noqa: E402
from tests.integration.test_playwright_journey import _require_chromium  # noqa: E402, F401

pytestmark = pytest.mark.black_box


@pytest.fixture
def network_site():
    release_stream = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path == "/events":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(b"data: connected\n\n")
                self.wfile.flush()
                release_stream.wait(10)
                return
            if self.path in ("/api/user", "/api/popup"):
                body = json.dumps({"name": "José"}, ensure_ascii=False).encode()
                content_type = "application/json"
            else:
                body = b'''<button onclick="fetch('/api/user')">Load user</button>
                <button onclick="window.stream = new EventSource('/events')">Watch events</button>'''
                content_type = "text/html"
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Set-Cookie", "session=test; HttpOnly")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        release_stream.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_sdk_checks_and_stores_fetches_and_open_stream_metadata(network_site, tmp_path):
    optics = Optics({
        "driver_sources": [{"playwright": {"enabled": True, "capabilities": {"headless": True}}}],
        "elements_sources": [{"playwright_find_element": {"enabled": True}}],
        "execution_output_path": str(tmp_path), "save_captures": False,
    })
    try:
        optics.launch_app(network_site)
        optics.press_element("Load user")
        found = optics.wait_for_network_response(r"/api/user$", status="200", body_contains="José", store_as="user")
        assert found["body"] == {"name": "José"}
        assert found["headers"]["set-cookie"] == "session=test; HttpOnly"
        assert json.loads(optics.get_element_value("user")[0]) == found
        optics.execute_script("() => { window.open('/api/popup'); }")
        popup = optics.wait_for_network_response(r"/api/popup$", status="200", timeout="3")
        assert popup["body"] == {"name": "José"}
        optics.go_back()
        optics.press_element("Watch events")
        metadata = optics.wait_for_network_response(r"/events$", status="200", include_body="false", store_as="stream")
        assert metadata["headers"]["content-type"] == "text/event-stream"
        assert metadata["body"] is None
        assert json.loads(optics.get_element_value("stream")[0]) == metadata
        with pytest.raises(OpticsError, match="body did not finish") as failure:
            optics.wait_for_network_response(r"/events$", body_contains="connected", timeout="0.05")
        assert failure.value.code == Code.E0401
    finally:
        optics.quit()


def test_suite_discovers_the_keyword_and_binds_metadata_options(network_site, tmp_path):
    (tmp_path / "config.yaml").write_text("""driver_sources:
  - playwright:
      enabled: true
      capabilities:
        headless: true
elements_sources:
  - playwright_find_element:
      enabled: true
save_captures: false
""", encoding="utf-8")
    (tmp_path / "test_cases.csv").write_text("test_case,test_step\nNetwork,Check network\n", encoding="utf-8")
    (tmp_path / "modules.csv").write_text(f"""module_name,module_step,param_1,param_2,param_3,param_4,param_5
Check network,Launch App,{network_site}
Check network,Press Element,Load user
Check network,Wait For Network Response,/api/user$,200,José,10,store_as=user
Check network,Press Element,Watch events
Check network,Wait For Network Response,/events$,200,include_body=false,store_as=stream
Check network,Close And Terminate App
""", encoding="utf-8")
    assert run_project(str(tmp_path), use_printer=False) is True

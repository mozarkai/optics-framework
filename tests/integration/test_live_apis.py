"""optics live on a project with an API file: Invoke API reaches the project's APIs, as a run does."""
import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

pytest.importorskip("playwright", reason="optics live needs a driver; the project uses headless playwright")

from optics_framework.common.instance_fallback import InstanceFallback  # noqa: E402
from optics_framework.common.llm_interface import LLMInterface  # noqa: E402
from optics_framework.helper.live import ActionStatus, LiveController, NLRunStatus  # noqa: E402

pytestmark = pytest.mark.black_box

CONFIG = """driver_sources:
  - playwright:
      enabled: true
      capabilities:
        headless: true
elements_sources:
  - playwright_find_element:
      enabled: true
  - playwright_page_source:
      enabled: true
  - playwright_screenshot:
      enabled: true
"""
ACCESS_TOKEN = "the-live-access-token-9"
REFRESH_TOKEN = "the-live-refresh-token-7"
PAGE = (b'<html><body><input aria-label="Coupon" id="coupon"><input aria-label="Voucher" id="voucher">'
        b'<input type="password" aria-label="PIN" id="pin"></body></html>')


class _Backend(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/":
            payload, kind = PAGE, "text/html"
        else:
            tokens = {"access_token": ACCESS_TOKEN, "refresh_token": REFRESH_TOKEN}
            payload, kind = json.dumps({"order": {"status": "shipped"}, **tokens}).encode(), "application/json"
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


class _TypesTheRefreshToken(LLMInterface):
    """Types the refresh token the GOAL names into the voucher field, then says done."""

    def __init__(self):
        self.turns = 0

    def generate(self, prompt, images=None, system=None, response_schema=None, *, temperature=None):
        self.turns += 1
        if self.turns > 1:
            return json.dumps({"last_step": "pass", "thought": "Typed.", "action": "done"})
        voucher = next(line.split()[0] for line in prompt.splitlines() if '"Voucher"' in line)
        return json.dumps({"last_step": "none", "thought": "Type it.", "action": "type", "target": voucher,
                           "text": REFRESH_TOKEN})


@pytest.fixture
def server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Backend)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def controller(tmp_path, server):
    (tmp_path / "config.yaml").write_text(CONFIG)
    (tmp_path / "elements.csv").write_text("Element_Name,Element_ID\nshop_user,asha\n")
    (tmp_path / "modules").mkdir()
    (tmp_path / "modules" / "modules.csv").write_text("module_name,module_step,param_1\nPause,Sleep,0\n")
    (tmp_path / "api.yaml").write_text(
        "api:\n  collections:\n    shop:\n      name: Shop\n"
        f"      base_url: {server}\n"
        "      apis:\n        order:\n          name: Read order\n          endpoint: /orders/1\n"
        "          request:\n            method: GET\n"
        "          expected_result:\n            extract:\n              order_status: $.order.status\n"
        "              access_token: $.access_token\n              refresh_token: $.refresh_token\n"
    )
    controller = LiveController(str(tmp_path))
    try:
        yield controller
    finally:
        controller.teardown()


def _on_a_new_thread(call, *args):
    """``call(*args)`` on a thread of its own, as the live TUI may run each command."""
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(call, *args).result()


def test_live_calls_a_project_api_and_keeps_its_extract(controller):
    assert controller.run_keyword("invoke_api shop.order").status is ActionStatus.PASS
    assert controller.session.elements.get_first("order_status") == "shipped"


def test_live_lists_the_calls_the_page_made(controller, server):
    for command in (f"launch_app {server}/", "execute_script \"fetch('/orders/1')\"", "wait_for_response /orders/1"):
        assert controller.run_keyword(command).status is ActionStatus.PASS
    listed = controller.run_keyword("get_network_calls")
    assert (listed.status, [(call["method"], call["status"], call["url"]) for call in listed.value]) == (
        ActionStatus.PASS, [("GET", 200, f"{server}/orders/1")],
    )


def test_live_never_saves_a_token_an_api_call_returned(controller, server, tmp_path):
    # The token is copied before the API call that teaches it, so only /save can tell it is a secret.
    for command in (f"launch_app {server}/", f"set_clipboard_text {ACCESS_TOKEN}", "invoke_api shop.order",
                    "enter_text css=#coupon ${access_token}", f"enter_text css=#coupon {ACCESS_TOKEN}",
                    "enter_text css=#voucher @:791", "enter_text css=#pin 42",
                    f"run_loop Pause ${{code}} '1 | {ACCESS_TOKEN}' store_as=${{runs}}",
                    f"run_loop Pause store_as=${{first}} ${{code}} '[\"{ACCESS_TOKEN}\"]'",
                    f"assert_equality ${{access_token}} {ACCESS_TOKEN} store_as=${{same}}"):
        assert _on_a_new_thread(controller.run_keyword, command).status is ActionStatus.PASS
    controller.session.optics.get_llm = lambda: InstanceFallback([_TypesTheRefreshToken()])
    ran = _on_a_new_thread(controller.run_natural_language, f"Type {REFRESH_TOKEN} into Voucher", lambda step: None)
    assert ran.status is NLRunStatus.UNVERIFIED, ran.message

    controller.save("Order ships", "Check Order")
    modules = (tmp_path / "modules" / "modules.csv").read_text()
    saved = modules + (tmp_path / "elements.csv").read_text() + (tmp_path / "test_cases" / "test_cases.csv").read_text()
    assert [secret for secret in (ACCESS_TOKEN, REFRESH_TOKEN, "@:791") if secret in saved] == []
    # A typed reference to an extract stays one, so the replay types the token the API returns then. A token any
    # keyword writes, one of a Run Loop's values among them, a value marked @: and one typed into a secret field go to
    # an element written <redacted>, and the step keeps its store_as.
    for step in ("Invoke Api,shop.order", "Enter Text,css=#coupon,${access_token}", "Set Clipboard Text,${secret_value",
                 "Enter Text,css=#voucher,${secret_value", "Enter Text,css=#pin,${secret_value",
                 "Enter Text,${voucher_input},${secret_value"):
        assert f"Check Order,{step}" in modules, modules
    loops = re.findall(r"^Check Order,Run Loop,Pause,(.*)$", modules, re.MULTILINE)
    assert [re.sub(r"secret_value\w*", "s", loop) for loop in loops] == [
        "${code},${s},store_as=${runs}", "store_as=${first},${code},${s}"], modules
    assert re.search(r"^Check Order,Assert Equality,\$\{access_token\},\$\{secret_value\w*\},store_as=same,*$", modules, re.MULTILINE), modules


def test_live_saves_no_token_inside_a_param_or_in_an_element_an_api_call_overwrote(tmp_path, server):
    (tmp_path / "config.yaml").write_text(CONFIG)
    (tmp_path / "elements.yaml").write_text("elements:\n  access_token: placeholder\n")
    (tmp_path / "modules").mkdir()
    (tmp_path / "modules" / "modules.csv").write_text("module_name,module_step,param_1\nPause,Sleep,0\n")
    (tmp_path / "api.yaml").write_text(
        f"api:\n  collections:\n    shop:\n      name: Shop\n      base_url: {server}\n"
        "      apis:\n        order:\n          name: Read order\n          endpoint: /orders/1\n"
        "          request:\n            method: GET\n"
        "          expected_result:\n            extract:\n              access_token: $.access_token\n"
    )
    controller = LiveController(str(tmp_path))
    try:
        for command in (f"launch_app {server}/", "invoke_api shop.order", f"enter_text css=#coupon 'Bearer {ACCESS_TOKEN}'"):
            assert controller.run_keyword(command).status is ActionStatus.PASS
        controller.save("Order ships", "Check Order")
        assert controller.run_keyword("sleep 0").status is ActionStatus.PASS
        controller.save("Order ships again", "Check Order Again")
    finally:
        controller.teardown()
    saved = {path.name: path.read_text() for path in tmp_path.rglob("*.csv")}
    assert {name for name, text in saved.items() if ACCESS_TOKEN in text} == set(), saved

"""Run checkout on Android Chrome and in the fixture's debuggable WebView."""

import os
from pathlib import Path
import subprocess  # nosec
from threading import Thread
from uuid import uuid4

import pytest

from android_checkout_fixture.server import CHECKOUT_TOKEN, CheckoutServer
from optics_framework.common.error import Code, OpticsError
from optics_framework.optics import Optics

pytestmark = pytest.mark.black_box


@pytest.fixture(scope="module")
def android_checkout():
    serial = os.environ.get("OPTICS_E2E_ANDROID_NETWORK_SERIAL")
    if not serial:
        pytest.skip("Set OPTICS_E2E_ANDROID_NETWORK_SERIAL to run on an Android device")
    apk = Path(os.environ["OPTICS_E2E_ANDROID_NETWORK_APK"])
    adb = ["adb", "-s", serial]
    subprocess.run([*adb, "install", "-r", str(apk)], check=True, timeout=60)  # nosec
    with CheckoutServer(("127.0.0.1", 0)) as server:
        port = f"tcp:{server.server_port}"
        subprocess.run([*adb, "reverse", port, port], check=True, timeout=10)  # nosec
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield serial, f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()
            subprocess.run([*adb, "reverse", "--remove", port], check=True, timeout=10)  # nosec


def _open_checkout(tmp_path, android_checkout, platform, mode):
    serial, root = android_checkout
    url = f"{root}/?mode={mode}&run={uuid4().hex}"
    caps = {
        "platformName": "Android",
        "appium:automationName": "UiAutomator2",
        "appium:udid": serial,
        "capture_responses": True,
    }
    if executable := os.environ.get("OPTICS_TEST_CHROMEDRIVER"):
        caps["appium:chromedriverExecutable"] = executable
    if platform == "chrome":
        caps.update({"browserName": "Chrome", "appium:noReset": True})
    else:
        caps.update({
            "appium:appPackage": "org.optics.checkout",
            "appium:appActivity": ".CheckoutActivity",
            "appium:optionalIntentArguments": f"--es checkoutUrl '{url}'",
        })
    return Optics({
        "execution_output_path": str(tmp_path),
        "driver_sources": [{"appium": {
            "enabled": True,
            "url": os.environ.get("OPTICS_E2E_APPIUM_URL", "http://127.0.0.1:4723"),
            "capabilities": caps,
        }}],
        "elements_sources": [
            {name: {"enabled": True}}
            for name in ("appium_find_element", "appium_page_source", "appium_web", "appium_screenshot")
        ],
    }), url


@pytest.mark.parametrize(("platform", "mode"), [
    ("chrome", "stale"),
    ("webview", "stale"),
    ("chrome", "rejected"),
    ("webview", "rejected"),
    ("webview", "missing"),
])
def test_android_checkout_checks_the_network_behind_the_banner(tmp_path, android_checkout, platform, mode):
    optics, url = _open_checkout(tmp_path, android_checkout, platform, mode)
    try:
        optics.add_element("checkout_token", f"@:{CHECKOUT_TOKEN}")
        optics.launch_app(url if platform == "chrome" else None)
        if platform == "webview":
            optics.press_element("Open checkout")
        optics.assert_presence("css=#place-order", timeout="15")
        # Chrome also exposes the checkout button on its native accessibility tree.
        optics.press_element(["Place order", "css=#place-order"] if platform == "chrome" else "css=#place-order")
        optics.assert_visibility("css=#banner", timeout="10")

        if mode == "rejected":
            with pytest.raises(OpticsError, match="stock rejected") as failure:
                optics.wait_for_response(
                    "/api/orders", method="POST", status="409", path="$",
                    condition="$['decision'] == 'order accepted'", timeout="5",
                )
            message = str(failure.value)
            assert failure.value.code == Code.E0401
            assert '"access_token": "****"' in message
            assert CHECKOUT_TOKEN not in message
        elif mode == "missing":
            response = optics.wait_for_response("/api/orders", method="POST", status="204", timeout="5")
            assert response["body"] is None
            assert response["reason"] == "empty"
        else:
            response = optics.wait_for_response("/api/orders", method="POST", status="200", timeout="5")
            assert response["body"] == {"accepted": True, "decision": "order accepted"}
            assert response["headers"].get("set-cookie") in (None, "***")
    finally:
        optics.quit()

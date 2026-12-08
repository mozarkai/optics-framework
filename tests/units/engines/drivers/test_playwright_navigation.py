import pytest

pytest.importorskip("playwright")

from playwright.async_api import Error as PlaywrightError  # noqa: E402

from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.engines.drivers.playwright import Playwright  # noqa: E402


def test_download_text_in_the_call_log_does_not_hide_a_navigation_error():
    class FailingPage:
        url = "about:blank"

        def is_closed(self):
            return False

        async def goto(self, *_args, **_kwargs):
            raise PlaywrightError(
                "Page.goto: net::ERR_CONNECTION_REFUSED\n"
                "Call log:\n"
                '  - navigating to "http://127.0.0.1/Download is starting"'
            )

    driver = Playwright({})
    driver.page = FailingPage()

    with pytest.raises(OpticsError, match="ERR_CONNECTION_REFUSED") as caught:
        driver.launch_app("http://127.0.0.1/Download is starting")

    assert caught.value.code == Code.E0102
    assert isinstance(caught.value.__cause__, PlaywrightError)

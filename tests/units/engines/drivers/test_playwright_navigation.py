import pytest

pytest.importorskip("playwright")

from playwright.async_api import Error as PlaywrightError  # noqa: E402

from optics_framework.engines.drivers.playwright import Playwright  # noqa: E402


async def test_download_text_in_the_call_log_does_not_hide_a_navigation_error():
    class FailingPage:
        url = "about:blank"

        async def goto(self, *_args, **_kwargs):
            raise PlaywrightError(
                "Page.goto: net::ERR_CONNECTION_REFUSED\n"
                "Call log:\n"
                '  - navigating to "http://127.0.0.1/Download is starting"'
            )

    driver = Playwright({})
    driver.page = FailingPage()

    with pytest.raises(PlaywrightError, match="ERR_CONNECTION_REFUSED"):
        await driver._navigate_to("http://127.0.0.1/Download is starting")

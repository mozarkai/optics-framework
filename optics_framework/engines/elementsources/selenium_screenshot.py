from optics_framework.common.elementsource_interface import EncodedScreenshotSource
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.utils import capture_base64_screenshot_bytes


class SeleniumScreenshot(EncodedScreenshotSource):
    REQUIRED_DRIVER_TYPE = "selenium"

    def _require_driver(self):
        if self.driver is None:
            internal_logger.error("Selenium driver is not initialized for SeleniumScreenshot.")
            raise RuntimeError("Selenium driver is not initialized for SeleniumScreenshot.")
        return self.driver

    def capture_screenshot_bytes(self) -> bytes:
        """Return native PNG bytes via Selenium's base64 endpoint, retrying truncated responses from remote Grid nodes."""
        webdriver = self._require_driver().require_webdriver()
        return capture_base64_screenshot_bytes(webdriver.get_screenshot_as_base64, "Selenium")

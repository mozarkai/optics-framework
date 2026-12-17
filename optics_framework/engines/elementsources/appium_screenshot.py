from appium.webdriver.webdriver import WebDriver
from optics_framework.common.elementsource_interface import EncodedScreenshotSource
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.utils import capture_base64_screenshot_bytes


class AppiumScreenshot(EncodedScreenshotSource):
    REQUIRED_DRIVER_TYPE = "appium"

    def _require_driver(self) -> WebDriver:
        if self.driver is None:
            internal_logger.error(
                "Appium driver is not initialized for AppiumScreenshot."
            )
            raise RuntimeError(
                "Appium driver is not initialized for AppiumScreenshot."
            )
        if hasattr(self.driver, "driver"):
            return self.driver.driver
        return self.driver

    def capture_screenshot_bytes(self) -> bytes:
        """Return native PNG bytes via Appium's base64 endpoint, retrying truncated responses from busy remote hubs."""
        if not getattr(self.driver, "can_native_screenshot", lambda: True)():
            raise OpticsError(Code.E0303, message="This TV cannot take a screenshot through Appium; use camera_screenshot")
        off = getattr(self.driver, "screenshots_off", lambda: None)()
        if off:
            raise OpticsError(Code.E0301, message=off)
        driver = self._require_driver()
        return capture_base64_screenshot_bytes(driver.get_screenshot_as_base64, "Appium")

from typing import Optional, Any, List
from appium.webdriver.webdriver import WebDriver
from optics_framework.common.elementsource_interface import EncodedScreenshotSource
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.utils import capture_base64_screenshot_bytes


class AppiumScreenshot(EncodedScreenshotSource):
    REQUIRED_DRIVER_TYPE = "appium"

    driver: Optional[Any]  # Can be Appium WebDriver or Appium wrapper

    def __init__(self, driver: Optional[Any] = None):
        self.driver = driver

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
        driver = self._require_driver()
        return capture_base64_screenshot_bytes(driver.get_screenshot_as_base64, "Appium")

    def get_interactive_elements(self, filter_config: Optional[List[str]] = None):
        internal_logger.exception("AppiumScreenshot does not support getting interactive elements.")
        raise NotImplementedError(
            "AppiumScreenshot does not support getting interactive elements."
        )

    def assert_elements(self, elements, timeout=30, rule='any') -> None:
        internal_logger.exception("AppiumScreenshot does not support asserting elements.")
        raise NotImplementedError("AppiumScreenshot does not support asserting elements.")

    def locate(self, element, index=None) -> tuple:
        internal_logger.exception("AppiumScreenshot does not support locating elements.")
        raise NotImplementedError("AppiumScreenshot does not support locating elements.")

    def locate_using_index(self):
        internal_logger.exception("AppiumScreenshot does not support locating elements using index.")
        raise NotImplementedError("AppiumScreenshot does not support locating elements using index.")

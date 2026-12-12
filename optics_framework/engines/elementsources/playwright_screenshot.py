from typing import Optional, Any, List

from playwright.sync_api import Page
from optics_framework.common.elementsource_interface import EncodedScreenshotSource
from optics_framework.common.logging_config import internal_logger


class PlaywrightScreenshot(EncodedScreenshotSource):
    REQUIRED_DRIVER_TYPE = "playwright"

    page: Optional[Page]

    def __init__(self, driver: Optional[Any] = None):
        self.driver = driver
        self.page = None

    def _require_page(self):
        if self.driver is None or not hasattr(self.driver, "page"):
            raise RuntimeError(
                "Playwright driver is not initialized for PlaywrightScreenshot"
            )
        self.page = self.driver.page
        return self.page

    def capture_screenshot_bytes(self) -> bytes:
        """Return viewport PNG bytes at CSS scale so OCR/image coordinates match ``mouse.click`` on high-DPR displays."""
        page = self._require_page()
        try:
            internal_logger.debug("Capturing Playwright screenshot")
            return self.driver.run(page.screenshot(full_page=False, scale="css"))
        except Exception as e:
            internal_logger.warning(
                "Error capturing Playwright screenshot bytes: %s", e, exc_info=True
            )
            raise RuntimeError(f"Error capturing Playwright screenshot bytes: {e}") from e

    def get_interactive_elements(self, filter_config: Optional[List[str]] = None):
        internal_logger.exception(
            "PlaywrightScreenshot does not support getting interactive elements."
        )
        raise NotImplementedError(
            "PlaywrightScreenshot does not support getting interactive elements."
        )

    def assert_elements(self, elements, timeout=30, rule="any") -> None:
        internal_logger.exception(
            "PlaywrightScreenshot does not support asserting elements."
        )
        raise NotImplementedError(
            "PlaywrightScreenshot does not support asserting elements."
        )

    def locate(self, element, index=None) -> tuple:
        internal_logger.exception(
            "PlaywrightScreenshot does not support locating elements."
        )
        raise NotImplementedError(
            "PlaywrightScreenshot does not support locating elements."
        )

    def locate_using_index(self):
        internal_logger.exception(
            "PlaywrightScreenshot does not support locating elements using index."
        )
        raise NotImplementedError(
            "PlaywrightScreenshot does not support locating elements using index."
        )

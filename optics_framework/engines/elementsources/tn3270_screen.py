"""TN3270E element source projecting the 3270 buffer as XML, locators, and CRT PNG."""

from __future__ import annotations

import time
from typing import Any, List, Optional, Tuple

import numpy as np

from optics_framework.common import utils
from optics_framework.common.elementsource_interface import EncodedScreenshotSource
from optics_framework.common.error import Code, ElementNotFound, OpticsError
from optics_framework.common.logging_config import internal_logger
from optics_framework.engines.drivers.tn3270_model import Element3270, Field3270, PFKey


class Tn3270Screen(EncodedScreenshotSource):
    """Unified element source for the ``tn3270`` driver (locators, XML, PNG, interactive rows)."""

    NAME = "tn3270_screen"
    REQUIRED_DRIVER_TYPE = "tn3270"

    def __init__(self, driver: Optional[Any] = None) -> None:
        self.driver = driver

    def _require_driver(self) -> Any:
        if self.driver is None:
            raise OpticsError(Code.E0101, message="Tn3270 driver is not initialized for Tn3270Screen.")
        return self.driver

    def _strict_element_match(self) -> bool:
        try:
            return bool(self.driver.event_sdk.config_handler.config.strict_element_match)
        except AttributeError:
            return False

    def capture_screenshot_bytes(self) -> bytes:
        return self._require_driver().render_png()

    def capture(self) -> np.ndarray:
        return self._require_driver().snapshot(drain=True).render_bgr()

    def get_page_source(self) -> Tuple[str, str]:
        xml_text = self._require_driver().render_xml()
        return xml_text, str(utils.get_timestamp())

    def get_interactive_elements(
        self,
        filter_config: Optional[List[str]] = None,  # noqa: ARG002 - ElementSourceInterface contract
        compact: bool = False,
    ) -> list:
        screen = self._require_driver().snapshot(drain=True)
        return screen.to_interactive_elements(compact=compact)

    def can_locate(self, element: str) -> bool:
        if utils.is_terminal_locator(element):
            return True
        el_type = utils.determine_element_type(element)
        if el_type in ("Image", "CSS", "Class"):
            return False
        if el_type == "XPath" and utils.is_dom_only_xpath(element):
            return False
        return True

    def _find_matches(self, element: str) -> list[Element3270]:
        screen = self._require_driver().snapshot(drain=True)
        return screen.locate(element, strict=self._strict_element_match())

    def locate(self, element: Any, index: int | None = None) -> Optional[Element3270]:
        if not self.can_locate(str(element)):
            return None
        matches = self._find_matches(str(element))
        if not matches:
            return None
        idx = int(index or 0)
        utils.warn_if_ambiguous(str(element), len(matches), idx)
        if 0 <= idx < len(matches):
            return matches[idx]
        return None

    def count(self, element: str) -> Optional[int]:
        if not self.can_locate(element):
            return None
        return len(self._find_matches(element))

    def check_elements(self, elements: list[str], visible: bool = False) -> list[bool]:  # noqa: ARG002
        screen = self._require_driver().snapshot(drain=True)
        strict = self._strict_element_match()
        return [
            self.can_locate(el) and bool(screen.locate(el, strict=strict))
            for el in elements
        ]

    def _assert_with_rule(self, elements: Any, timeout: int, rule: str) -> None:
        targets = [elements] if isinstance(elements, str) else list(elements)
        deadline = time.monotonic() + max(0, int(timeout))
        want_all = rule.strip().lower() == "all"
        while True:
            hits = self.check_elements(targets)
            if all(hits) if want_all else any(hits):
                return
            if time.monotonic() >= deadline:
                missing = [el for el, ok in zip(targets, hits) if not ok]
                internal_logger.debug("Tn3270Screen assertion timed out for %s", missing)
                raise ElementNotFound(missing[0] if missing else str(elements))
            time.sleep(0.1)

    def assert_elements(self, elements: Any, timeout: int = 30, rule: str = "any") -> None:
        self._assert_with_rule(elements, timeout, rule)

    def assert_elements_visible(self, elements: Any, timeout: int = 30, rule: str = "any") -> None:
        self._assert_with_rule(elements, timeout, rule)

    def get_bbox_for_element(
        self, element: Any
    ) -> Optional[Tuple[Tuple[int, int], Tuple[int, int]]]:
        if not isinstance(element, (Field3270, PFKey)):
            return None
        screen = self._require_driver().snapshot(drain=False)
        return element.bbox(screen.cols)

    def get_element_bboxes(
        self, elements: list
    ) -> List[Optional[Tuple[Tuple[int, int], Tuple[int, int]]]]:
        screen = self._require_driver().snapshot(drain=False)
        strict = self._strict_element_match()
        boxes: List[Optional[Tuple[Tuple[int, int], Tuple[int, int]]]] = []
        for el in elements:
            if not self.can_locate(str(el)):
                boxes.append(None)
                continue
            matches = screen.locate(str(el), strict=strict)
            boxes.append(matches[0].bbox(screen.cols) if matches else None)
        return boxes

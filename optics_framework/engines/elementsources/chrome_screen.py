"""Unified element source for the ``chrome`` real-browser bridge driver."""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any, NamedTuple

from lxml import etree  # type: ignore

from optics_framework.common import poll_wait, utils
from optics_framework.common.elementsource_interface import EncodedScreenshotSource
from optics_framework.common.error import Code, ElementNotFound, OpticsError
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.page_masking import masked_page
from optics_framework.engines.drivers.chrome_bridge.locator import ChromeElement
from optics_framework.engines.elementsources.playwright_page_source import html_with_frames

_POLL_INTERVAL_S = 0.2
_RULES = {"any": any, "all": all}
_TOP = SimpleNamespace(main_frame=0)


class _Frame(NamedTuple):
    """A child frame of the bridge's page source, in the shape ``html_with_frames`` nests."""

    frame: int
    parent: int
    index: int
    count: int
    attrs: dict


def _nested(source: dict) -> str:
    """The top document's HTML with each frame's body in an ``<optics-frame>`` right after the iframe that shows it."""
    html = str(source.get("html") or "")
    frames = [frame for frame in source.get("frames") or [] if frame.get("html")]
    if not frames:
        return html
    iframes = {0: source.get("iframes") or []} | {frame["frameId"]: frame.get("iframes") or [] for frame in frames}
    shown = []
    for frame in frames:
        siblings = iframes.get(frame["parentId"], [])
        attrs = siblings[frame["index"]] if 0 <= frame["index"] < len(siblings) else {}
        shown.append((_Frame(frame["frameId"], frame["parentId"], frame["index"], len(siblings), attrs), etree.HTML(frame["html"])))
    return html_with_frames(_TOP, etree.HTML(html), shown)


class ChromeScreen(EncodedScreenshotSource):
    """Unified element source for the ``chrome`` driver (locators, DOM HTML, PNG, interactive rows)."""

    NAME = "chrome_screen"
    REQUIRED_DRIVER_TYPE = "chrome"
    polls_for_element = True

    def __init__(self, driver: Any | None = None) -> None:
        self.driver = driver

    def _require_driver(self) -> Any:
        return utils.require_driver(self.driver, "ChromeScreen")

    def capture_screenshot_bytes(self) -> bytes:
        return self._require_driver().capture_png()

    def get_page_source(self) -> tuple[str, str]:
        _, safe_html = masked_page(_nested(self._require_driver().page_source()))
        return safe_html, str(utils.get_timestamp())

    def get_interactive_elements(
        self,
        filter_config: list[str] | None = None,
        compact: bool = False,
    ) -> list:
        return self._require_driver().interactive_elements(filter_config=filter_config, compact=compact)

    def can_locate(self, element: str) -> bool:
        return utils.determine_element_type(element) != "Image"

    def locate(self, element: Any, index: int | None = None) -> ChromeElement | None:
        driver = self._require_driver()
        if not self.can_locate(str(element)):
            return None
        idx = int(index or 0)
        matches = driver.wait_for_element(str(element), exact=utils.strict_element_match(driver), visible_only=True, index=idx)
        if not matches:
            raise ElementNotFound(str(element))
        utils.warn_if_ambiguous(str(element), len(matches), idx)
        if 0 <= idx < len(matches):
            return matches[idx]
        raise ElementNotFound(str(element))

    def count(self, element: str) -> int | None:
        if not self.can_locate(element):
            return None
        driver = self._require_driver()
        return driver.count_matches(element, exact=utils.strict_element_match(driver))

    def check_elements(self, elements: list[str], visible: bool = False) -> list[bool]:
        driver = self._require_driver()
        strict = utils.strict_element_match(driver)
        return [
            self.can_locate(el) and bool(driver.locate_raw(el, exact=strict, visible_only=visible))
            for el in elements
        ]

    @staticmethod
    def _raise_missing(targets: list[str], hits: list[bool], fallback: Any) -> None:
        missing = [el for el, ok in zip(targets, hits) if not ok]
        internal_logger.debug("[ChromeScreen] Assertion timed out for %s", missing)
        raise ElementNotFound(missing[0] if missing else str(fallback))

    def _assert_with_rule(self, elements: Any, timeout: int, rule: str, *, visible: bool) -> None:
        matcher = _RULES.get(rule.strip().lower())
        if matcher is None:
            raise OpticsError(Code.E0403, message="Invalid rule. Use 'any' or 'all'")
        targets = [elements] if isinstance(elements, str) else list(elements)
        deadline = time.monotonic() + max(0, int(timeout))
        while True:
            hits = self.check_elements(targets, visible=visible)
            if matcher(hits):
                return
            if time.monotonic() >= deadline:
                self._raise_missing(targets, hits, elements)
            poll_wait.round_missed()
            time.sleep(_POLL_INTERVAL_S)

    def assert_elements(self, elements: Any, timeout: int = 30, rule: str = "any") -> None:
        self._assert_with_rule(elements, timeout, rule, visible=False)

    def assert_elements_visible(self, elements: Any, timeout: int = 30, rule: str = "any") -> None:
        self._assert_with_rule(elements, timeout, rule, visible=True)

    def get_element_bboxes(
        self, elements: list
    ) -> list[tuple[tuple[int, int], tuple[int, int]] | None]:
        driver = self._require_driver()
        strict = utils.strict_element_match(driver)
        out: list[tuple[tuple[int, int], tuple[int, int]] | None] = []
        for el in elements:
            if not self.can_locate(str(el)):
                out.append(None)
                continue
            matches = driver.locate_raw(str(el), exact=strict, visible_only=True)
            out.append(matches[0].bbox() if matches else None)
        return out

    def get_bbox_for_element(
        self, element: Any
    ) -> tuple[tuple[int, int], tuple[int, int]] | None:
        if isinstance(element, ChromeElement):
            return element.bbox()
        return None

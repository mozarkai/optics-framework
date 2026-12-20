from abc import ABC, abstractmethod
from typing import Any, Optional, List, Tuple
import numpy
from optics_framework.common.image_decode import decode_image
from optics_framework.common.page_masking import cached_masked_appium_source, cached_masked_page
from optics_framework.common.session_liveness import raise_if_session_dead

class ScreenPoint(tuple):
    """An ``(x, y)`` point from :meth:`ElementSourceInterface.locate` with whatever the source read about the element there."""

    text: str | None
    covered: bool
    enabled: bool | None
    checked: bool | None

    def __new__(
        cls, x: int, y: int, *, text: str | None = None, covered: bool = False,
        enabled: bool | None = None, checked: bool | None = None,
    ) -> "ScreenPoint":
        point = super().__new__(cls, (x, y))
        point.text = text
        point.covered = covered
        point.enabled = enabled
        point.checked = checked
        return point


class ElementSourceInterface(ABC):
    """Base interface for screen element sources; unoverridden capability methods raise NotImplementedError."""

    #: True when this source's elements sit inside another source's screen (a web page in an app) and add to it.
    SUPPLEMENTS_SCREEN_ELEMENTS: bool = False
    driver: Optional[Any] = None
    tree: Optional[Any] = None
    root: Optional[Any] = None

    def __init__(self, driver: Optional[Any] = None) -> None:
        self.driver = driver
        self._masked_cache: dict = {}

    def _cached_masked_page(self, html: str) -> Tuple[Any, str]:
        """``masked_page`` reusing this source's previous parse when the page is unchanged."""
        return cached_masked_page(self.__dict__.setdefault("_masked_cache", {}), html)

    def _cached_masked_appium(self, driver: Any, source: str) -> Tuple[Any, str]:
        """``masked_appium_source`` reusing this source's previous parse when unchanged."""
        return cached_masked_appium_source(self.__dict__.setdefault("_masked_cache", {}), driver, source)

    def capture(self) -> numpy.ndarray:
        """Capture the current screen state."""
        raise NotImplementedError(f"{self.__class__.__name__} does not support capture")

    def capture_screenshot_bytes(self) -> bytes:
        """Return the current screen as encoded PNG bytes."""
        import cv2  # local import — cv2 is a runtime dep, not needed at module load
        frame = self.capture()
        _, buf = cv2.imencode(".png", frame)
        return bytes(buf)

    def locate(self, element: Any, index: int | None = None) -> tuple:
        """Locate an element within the current screen state, returning window-space ``(x, y)`` or a driver handle."""
        raise NotImplementedError(f"{self.__class__.__name__} does not support locate")

    def can_locate(self, element: str) -> bool:
        """Whether this source can look ``element`` up."""
        return True

    def count(self, element: str) -> Optional[int]:
        """How many nodes ``element`` matches now; None when this source cannot tell."""
        return None

    def assert_elements(self, elements: Any, timeout: int = 30, rule: str = 'any') -> None:
        """Assert element presence on screen until ``rule`` (``'any'`` or ``'all'``) is met or ``timeout`` expires."""
        raise NotImplementedError(f"{self.__class__.__name__} does not support assert_elements")

    def check_elements(self, elements: list[str], visible: bool = False) -> list[bool]:
        """One look, no waiting: whether each element is present (visible when ``visible``) right now."""
        assert_method = self.assert_elements_visible if visible else self.assert_elements
        found = []
        for element in elements:
            try:
                # 0 would skip the `while elapsed < timeout` loops most sources poll with
                found.append(assert_method([element], 1, "any") is not False)
            except Exception as e:
                raise_if_session_dead(e)
                found.append(False)
        return found

    def get_element_bboxes(
        self, elements: list
    ) -> List[Optional[Tuple[Tuple[int, int], Tuple[int, int]]]]:
        """Return ``((x1, y1), (x2, y2))`` bounding boxes in pixel coordinates for each element identifier, or ``None`` if not available."""
        return [None] * len(elements)

    def get_bbox_for_element(
        self, element: Any
    ) -> Optional[Tuple[Tuple[int, int], Tuple[int, int]]]:
        """Return ``((x1, y1), (x2, y2))`` bounding box for an already-located element in screenshot coordinates, or ``None`` if not available."""
        return None

    def get_page_source(self) -> Tuple[str, str]:
        """Return ``(page_source, timestamp)`` for the current screen."""
        raise NotImplementedError(f"{self.__class__.__name__} does not support get_page_source")

    def assert_elements_visible(self, elements: Any, timeout: int = 30, rule: str = 'any') -> Any:
        """Assert that elements are currently rendered/visible on screen."""
        raise NotImplementedError(f"{self.__class__.__name__} does not support assert_elements_visible")

    def get_interactive_elements(self, filter_config: Optional[List[str]] = None, compact: bool = False) -> list:
        """Retrieve a list of interactive elements on the current screen."""
        raise NotImplementedError(f"{self.__class__.__name__} does not support get_interactive_elements")


class EncodedScreenshotSource(ElementSourceInterface):
    """A source whose backend returns encoded screenshots; the decode is shared, with its size limits."""

    @abstractmethod
    def capture_screenshot_bytes(self) -> bytes:
        """The screen as encoded image bytes from the backend."""

    def capture(self) -> numpy.ndarray:
        return decode_image(self.capture_screenshot_bytes())

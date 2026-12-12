from abc import ABC, abstractmethod
from typing import Any, Optional, List, Tuple
import numpy
from optics_framework.common.image_decode import decode_image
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
    """
    Abstract base class for element source drivers.

    This interface defines methods for capturing and interacting with screen elements
    (e.g., images, UI components) within an application or environment, implementing
    the :class:`ElementSourceInterface`.

    Implementers should handle specific element types (e.g., image bytes, templates)
    as needed.
    """

    #: True when this source's elements sit inside another source's screen (a web page in an app) and add to it.
    SUPPLEMENTS_SCREEN_ELEMENTS: bool = False

    @abstractmethod
    def capture(self) -> numpy.ndarray:
        """Capture the current screen state."""
        pass

    def capture_screenshot_bytes(self) -> bytes:
        """Return the current screen as encoded PNG bytes.

        Combines the numpy and bytes screenshot paths into one call. Backends that can
        return native encoded bytes (e.g. Appium, Playwright) should override this for
        efficiency; the default implementation encodes the result of :meth:`capture`.
        """
        import cv2  # local import — cv2 is a runtime dep, not needed at module load
        frame = self.capture()
        _, buf = cv2.imencode(".png", frame)
        return bytes(buf)

    @abstractmethod
    def locate(self, element: Any, index: int | None = None) -> tuple:
        """Locate an element within the current screen state.

        Returns an ``(x, y)`` center tuple (or driver element handle), or ``None`` if not found.
        Coordinates must be in the driver's window space (``get_window_size``), which AOI
        filtering compares against.
        """
        pass

    def can_locate(self, element: str) -> bool:
        """Whether this source can look ``element`` up."""
        return True

    def count(self, element: str) -> Optional[int]:
        """How many nodes ``element`` matches now; None when this source cannot tell."""
        return None

    @abstractmethod
    def assert_elements(self, elements: Any, timeout: int = 30, rule: str = 'any') -> None:
        """Assert the presence of elements on the screen, waiting up to ``timeout`` seconds until ``rule`` (``'any'`` for at least one, ``'all'`` for all) is met."""
        pass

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
        """Get the page source and timestamp of the current screen as ``(page_source, timestamp)``.
        Optional: raise NotImplementedError if this element source does not support it.
        """
        raise NotImplementedError(
            f"{self.__class__.__name__} does not support get_page_source"
        )

    def assert_elements_visible(self, elements: Any, timeout: int = 30, rule: str = 'any') -> Any:
        """Assert that elements are currently rendered/visible on screen -- distinct from
        :meth:`assert_elements`, which only checks presence in the underlying page
        source/DOM (visible or not).
        Optional: raise NotImplementedError if this element source cannot distinguish
        visibility from presence (e.g. vision-based sources, where anything found is
        inherently on-screen already).

        Waits up to ``timeout`` seconds until ``rule`` (``'any'`` for at least one,
        ``'all'`` for all) is met; raises ``TimeoutError`` if the rule is not satisfied.
        """
        raise NotImplementedError(
            f"{self.__class__.__name__} does not support assert_elements_visible"
        )

    @abstractmethod
    def get_interactive_elements(self, filter_config: Optional[List[str]] = None, compact: bool = False) -> list:
        """Retrieve a list of interactive elements on the current screen.

        ``filter_config`` filters by element type (e.g., ``["buttons", "inputs"]``).
        When ``compact`` is True, return only actionable elements (folded labels) plus
        standalone visible text; callers forward ``compact`` only to implementations
        that declare it, so sources on the legacy two-argument signature still work
        and return their full list.
        """
        pass


class EncodedScreenshotSource(ElementSourceInterface):
    """A source whose backend returns encoded screenshots; the decode is shared, with its size limits."""

    @abstractmethod
    def capture_screenshot_bytes(self) -> bytes:
        """The screen as encoded image bytes from the backend."""

    def capture(self) -> numpy.ndarray:
        return decode_image(self.capture_screenshot_bytes())

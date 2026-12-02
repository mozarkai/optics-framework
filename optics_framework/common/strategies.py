from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
import heapq
import inspect
import math
import queue
import threading
import time
from typing import Callable, Iterator, List, NamedTuple, Tuple, Generator, Set, Optional, Any
import cv2
import numpy as np
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.elementsource_interface import ElementSourceInterface
from optics_framework.common import utils
from optics_framework.common.logging_config import internal_logger, execution_logger
from optics_framework.common.execution_tracer import execution_tracer
from optics_framework.engines.vision_models.base_methods import match_and_annotate
from optics_framework.common.error import Code, ElementNotFound, OpticsError, plain
from optics_framework.common.session_liveness import raise_if_session_dead
from optics_framework.common.text_match import TextMatch, find_text

# Constants
TEXT_DETECTION_NOT_AVAILABLE_MSG = "No text detection (OCR) engine is configured."
# The class of a screen row read by OCR, which knows only the text and where it is.
OCR_TEXT_CLASS = "Text"
SCREENSHOT_FAILED_MSG = "Could not take a screenshot"
# Below this, OCR is guessing at an icon or a mark; such a guess is not listed as a screen row.
OCR_ROW_MIN_CONFIDENCE = 0.2
OCR_NOT_TRIED_MSG = "OCR is off, so text that shows only in images was not searched. Add a text_detection engine to config.yaml to search it."
NO_SCREEN_MSG = (
    "No elements_sources entry is enabled, so Optics cannot see the screen. "
    "Add one (for example camera_screenshot) to find elements, check them or take screenshots."
)

_held_frames: ContextVar[dict[int, Any] | None] = ContextVar("held_frames", default=None)


@contextmanager
def one_capture_per_source() -> Iterator[None]:
    """Inside, each source's screen is captured once and shared; a nested block shares the outer one's frames."""
    token = _held_frames.set({}) if _held_frames.get() is None else None
    try:
        yield
    finally:
        if token is not None:
            _held_frames.reset(token)


def drop_held_frames() -> None:
    """The screen has moved on: the next capture of each source is new."""
    held = _held_frames.get()
    if held:
        held.clear()


@contextmanager
def changing_screen() -> Iterator[None]:
    """Around an action: the frames held before it are dropped, and every capture inside it is new."""
    drop_held_frames()
    token = _held_frames.set(None)
    try:
        yield
    finally:
        _held_frames.reset(token)


def checked_rule(rule: str) -> str:
    """``rule`` in lower case, or E0205 when it is not ``any`` or ``all``."""
    rule = rule.lower()
    if rule not in ("any", "all"):
        raise OpticsError(Code.E0205, message="Invalid rule. Use 'any' or 'all'.")
    return rule


def screen_of(source: ElementSourceInterface) -> Any:
    """``source``'s screen: the frame held for it, else a new capture."""
    held = _held_frames.get()
    if held is None:
        return source.capture()
    frame = held.get(id(source))
    if frame is None:
        frame = source.capture()
        if frame is not None:
            held[id(source)] = frame
    return frame


class LocateValueWithFrame(NamedTuple):
    """Result from vision strategies: coordinates (or value) plus optional annotated image."""
    value: Tuple[int, int] | object
    annotated_frame: Optional[Any]


class LocatorStrategy(ABC):
    """Abstract base class for element location strategies."""

    @property
    @abstractmethod
    def element_source(self) -> ElementSourceInterface:
        pass

    @abstractmethod
    def locate(
        self, element: str, index: int = 0
    ) -> Optional[object | Tuple[int, int] | LocateValueWithFrame]:
        """Locates an element and returns either an element object or coordinates (x, y).

        :param element: The element identifier (e.g., XPath, text, image path).
        :param index: The index of the element if multiple matches are found.
        :return: Either an element object, a tuple of (x, y) coordinates,
            a LocateValueWithFrame (vision strategies), or None if not found.
        """
        pass

    @abstractmethod
    def check_elements(
        self, elements: list[str], visible: bool, frame: np.ndarray | None
    ) -> tuple[list[bool], np.ndarray | None]:
        """One look per element, no waiting; returns the hits and an annotated frame when the strategy drew one."""

    def can_assert(self, element: str) -> bool:
        """Whether this strategy can look ``element`` up."""
        return True

    @staticmethod
    @abstractmethod
    def supports(element_type: str, element_source: ElementSourceInterface) -> bool:
        """Determines if this strategy supports the given element type and source.

        :param element_type: The type of element (e.g., 'XPath', 'Text', 'Image').
        :param element_source: The source to check compatibility with.
        :return: True if supported, False otherwise.
        """
        pass

    @staticmethod
    def _is_method_implemented(element_source: ElementSourceInterface, method_name: str) -> bool:
        """Checks if the method is implemented and not a stub.

        :param element_source: The source to inspect.
        :param method_name: The name of the method to check.
        :return: True if implemented, False if abstract or a stub.
        """
        if not hasattr(element_source, method_name):
            # The method is not implemented at all
            return False
        method = getattr(element_source, method_name)
        if inspect.isabstract(method):
            return False
        try:
            source = inspect.getsource(method)
            # Check if the method is just a stub (entire method body is just raise NotImplementedError)
            lines = [line.strip() for line in source.split('\n') if line.strip() and not line.strip().startswith('#')]
            # Filter out docstrings and function definition
            body_lines = []
            in_docstring = False
            for line in lines:
                if line.startswith('def '):
                    continue
                if '"""' in line or "'''" in line:
                    in_docstring = not in_docstring
                    continue
                if not in_docstring and not line.startswith('"""') and not line.startswith("'''"):
                    body_lines.append(line)

            # If any body line raises NotImplementedError, it's not implemented
            if any("raise NotImplementedError" in line for line in body_lines):
                return False
            return True
        except (OSError, TypeError):
            return True

    def _annotated_screen(self, elements: list[str]) -> np.ndarray | None:
        """The current screen with ``elements`` boxed, when captures are saved and a screenshot can be taken."""
        strategy_manager = getattr(self, '_strategy_manager', None)
        if strategy_manager is None or not strategy_manager.annotate_assertions:
            return None
        try:
            frame = strategy_manager.capture_screenshot()
        except Exception as e:
            internal_logger.exception("Failed to capture screenshot for an assertion: %s", e)
            frame = None
        if frame is None:
            return None
        read = getattr(self.element_source, "get_element_bboxes", None)
        boxed = boxed_frame(frame, self.element_source, lambda: read(elements)) if read else None
        return frame.copy() if boxed is None else boxed


class XPathStrategy(LocatorStrategy):
    """Strategy for locating elements via XPath."""

    def __init__(self, element_source: ElementSourceInterface, strategy_manager=None):
        self._element_source = element_source
        self._strategy_manager = strategy_manager

    @property
    def element_source(self) -> ElementSourceInterface:
        return self._element_source

    def locate(self, element: str, index: int = 0) -> Optional[object | Tuple[int, int]]:
        return self.element_source.locate(element, index)

    def can_assert(self, element: str) -> bool:
        return self.element_source.can_locate(element)

    def check_elements(
        self, elements: list[str], visible: bool, frame: np.ndarray | None
    ) -> tuple[list[bool], np.ndarray | None]:
        return self.element_source.check_elements(elements, visible), None

    @staticmethod
    def supports(element_type: str, element_source: ElementSourceInterface) -> bool:
        return element_type == "XPath" and LocatorStrategy._is_method_implemented(element_source, "locate")


class TextElementStrategy(LocatorStrategy):
    """Strategy for locating text elements directly via the element source."""

    def __init__(self, element_source: ElementSourceInterface, strategy_manager=None):
        self._element_source = element_source
        self._strategy_manager = strategy_manager

    @property
    def element_source(self) -> ElementSourceInterface:
        return self._element_source

    def locate(self, element: str, index: int = 0) -> Optional[object | Tuple[int, int]]:
        return self.element_source.locate(element, index)

    def can_assert(self, element: str) -> bool:
        return self.element_source.can_locate(element)

    def check_elements(
        self, elements: list[str], visible: bool, frame: np.ndarray | None
    ) -> tuple[list[bool], np.ndarray | None]:
        return self.element_source.check_elements(elements, visible), None

    @staticmethod
    def supports(element_type: str, element_source: ElementSourceInterface) -> bool:
        # Supports Text, CSS and Class types since element sources handle CSS and Class selectors too
        return element_type in ("Text", "CSS", "Class") and LocatorStrategy._is_method_implemented(element_source, "locate")

class TextDetectionStrategy(LocatorStrategy):
    """Strategy for locating text elements using text detection."""

    def __init__(self, element_source: ElementSourceInterface, text_detection, strategy_manager):
        self._element_source = element_source
        self.text_detection = text_detection
        self.strategy_manager = strategy_manager

    @property
    def element_source(self) -> ElementSourceInterface:
        return self._element_source

    def locate(self, element: str, index: int = 0) -> Optional[LocateValueWithFrame]:
        if self.text_detection is None:
            raise OpticsError(Code.E0201, message=TEXT_DETECTION_NOT_AVAILABLE_MSG)
        screenshot = screen_of(self.element_source)
        found = self.text_detection.find_element(screenshot, _ocr_text(element), index=index, strict=self._strict())
        if found is None:
            return None
        _, coor, bbox = found
        if coor is None or (
            isinstance(coor, tuple) and len(coor) == 2 and coor[0] is None and coor[1] is None
        ):
            return None
        annotated_frame = None
        if bbox is not None and len(bbox) == 2 and bbox[0] is not None and bbox[1] is not None:
            annotated_frame = utils.annotate(screenshot.copy(), [bbox])
        return LocateValueWithFrame(utils.screenshot_point_to_window(self.element_source, screenshot, coor), annotated_frame)

    def locate_with_aoi(self, element: str, aoi_x: float, aoi_y: float, aoi_width: float, aoi_height: float, index: float = 0) -> Optional[LocateValueWithFrame]:
        """
        Locate text element within a specified Area of Interest (AOI).

        :param element: The text element to locate
        :param aoi_x: X percentage of AOI top-left corner (0-100)
        :param aoi_y: Y percentage of AOI top-left corner (0-100)
        :param aoi_width: Width percentage of AOI (0-100)
        :param aoi_height: Height percentage of AOI (0-100)
        :return: Coordinates in the driver's window space
        """
        if self.text_detection is None:
            raise OpticsError(Code.E0201, message=TEXT_DETECTION_NOT_AVAILABLE_MSG)
        # Capture full screenshot
        full_screenshot = screen_of(self.element_source)

        # Crop screenshot to AOI
        try:
            cropped_screenshot, aoi_bounds = utils.crop_screenshot_to_aoi(
                full_screenshot, aoi_x, aoi_y, aoi_width, aoi_height
            )
        except ValueError as e:
            internal_logger.debug(f"AOI cropping failed for TextDetectionStrategy: {e}")
            raise OpticsError(Code.E0205, message=f"Invalid AOI parameters: {e}")

        # Find element in cropped screenshot
        found = self.text_detection.find_element(cropped_screenshot, _ocr_text(element), index=index, strict=self._strict())
        if found is None:
            return None
        _, coor, bbox = found

        if coor is None or (
            isinstance(coor, tuple) and len(coor) == 2 and coor[0] is None and coor[1] is None
        ):
            return None

        # Adjust coordinates back to full screenshot
        try:
            adjusted_coor = utils.adjust_coordinates_for_aoi(coor, aoi_bounds)
            internal_logger.debug(f"Text element '{element}' found at AOI coordinates {coor}, adjusted to full screenshot coordinates {adjusted_coor}")
            annotated_frame = None
            if bbox is not None and len(bbox) == 2 and bbox[0] is not None and bbox[1] is not None:
                adjusted_tl = utils.adjust_coordinates_for_aoi(bbox[0], aoi_bounds)
                adjusted_br = utils.adjust_coordinates_for_aoi(bbox[1], aoi_bounds)
                annotated_frame = utils.annotate(full_screenshot.copy(), [(adjusted_tl, adjusted_br)])
            window_coor = utils.screenshot_point_to_window(self.element_source, full_screenshot, adjusted_coor)
            return LocateValueWithFrame(window_coor, annotated_frame)
        except ValueError as e:
            internal_logger.debug(f"Coordinate adjustment failed for TextDetectionStrategy: {e}")
            raise OpticsError(Code.E0205, message=f"Coordinate adjustment failed: {e}")

    def screen_elements(self) -> List[dict]:
        """Every text OCR reads on the screen, in window coordinates and reading order, as tappable rows."""
        if self.text_detection is None:
            return []
        screenshot = screen_of(self.element_source)
        try:
            _, results = self.text_detection.detect_text(screenshot)
        except ValueError:
            return []
        results = results or []
        strict = self._strict()
        rows = []
        for box, text, confidence in results:
            # Google Vision reports no confidence.
            if not text.strip() or (confidence is not None and confidence < OCR_ROW_MIN_CONFIDENCE):
                continue
            xs, ys = [p[0] for p in box], [p[1] for p in box]
            index = _match_index(find_text(results, text, strict), (min(xs), min(ys), max(xs), max(ys)))
            if index is None:
                continue
            x1, y1 = utils.screenshot_point_to_window(self.element_source, screenshot, (min(xs), min(ys)))
            x2, y2 = utils.screenshot_point_to_window(self.element_source, screenshot, (max(xs), max(ys)))
            rows.append({
                "text": text.strip(), "bounds": {"x1": int(x1), "y1": int(y1), "x2": int(x2), "y2": int(y2)}, "act": ["tap"],
                "extra": {"class": OCR_TEXT_CLASS}, "ocr": True, "ocr_index": index,
            })
        return rows

    def _strict(self) -> bool:
        try:
            return bool(self.element_source.driver.event_sdk.config_handler.config.strict_element_match)
        except AttributeError:
            return False

    def can_assert(self, element: str) -> bool:
        # The Verifier groups css= with text; OCR must not search the screen for a selector.
        return utils.determine_element_type(element) != "CSS"

    def check_elements(
        self, elements: list[str], visible: bool, frame: np.ndarray | None
    ) -> tuple[list[bool], np.ndarray | None]:
        if self.text_detection is None:
            raise OpticsError(Code.E0201, message=TEXT_DETECTION_NOT_AVAILABLE_MSG)
        texts = [_ocr_text(element) for element in elements]
        found = dict.fromkeys(texts, False)
        _, ocr_results = self.text_detection.detect_text(frame.copy())
        annotated_frame = match_and_annotate(ocr_results, texts, found, frame.copy(), self._strict())
        return [found[text] for text in texts], annotated_frame

    @staticmethod
    def supports(element_type: str, element_source: ElementSourceInterface) -> bool:
        return element_type == "Text" and LocatorStrategy._is_method_implemented(element_source, "capture")


def _ocr_text(element: str) -> str:
    """The text OCR looks for; ``text=`` marks a label that reads like a file name or a path."""
    return utils.without_prefix(element, "text=")


def _match_index(matches: list[TextMatch], box: tuple) -> Optional[int]:
    """The position of the match that covers exactly this detection's box: the index a tap on it passes."""
    return next((n for n, (_, (tl, br)) in enumerate(matches) if max(abs(a - b) for a, b in zip((*tl, *br), box)) <= 1), None)


def _is_blind(error: Exception) -> bool:
    """A camera that cannot see the screen: no other element, strategy or retry finds anything on it."""
    return isinstance(error, OpticsError) and error.code == Code.E0305


class NoLocatorSource(OpticsError):
    """No configured strategy can look for the elements: a setup problem that waiting or scrolling cannot fix."""


def _quoted(elements: list) -> str:
    return ", ".join(f"'{element}'" for element in elements)


def _absent(missing: list, rule: str) -> str:
    """The elements an assertion did not see, as a sentence."""
    if len(missing) == 1:
        return f"{_quoted(missing)} is not on the screen."
    if rule == "any":
        return f"None of {_quoted(missing)} is on the screen."
    return f"{_quoted(missing)} are not on the screen."


def _invalid_xpath(element: str, effective: str, text_only: bool) -> Optional[OpticsError]:
    """Why a missed XPath may never match. Only a note: the device's own XPath engine may still accept it."""
    if text_only or utils.determine_element_type(element) != "XPath":
        return None
    problem = utils.xpath_problem(effective)
    if problem is None:
        return None
    return OpticsError(
        Code.E0201,
        message=f"'{element}' is not on the screen, and it is not valid XPath 1.0: {problem}",
        hint="Correct the XPath. Each [ and ( needs its ] and ), and each quote needs its closing quote.",
    )


def _not_found(element: str, effective: str, text_only: bool, cause: Optional[Exception], hint: Optional[str]) -> OpticsError:
    return ElementNotFound(element, cause=_invalid_xpath(element, effective, text_only) or cause, hint=hint)


def _assert_miss(
    elements: list, parsed: list, effective: list, state: "_AssertState", rule: str, ocr_skipped: bool
) -> OpticsError:
    missing = [i for i, looked in enumerate(effective) if not state.found.get(looked)] or list(range(len(elements)))
    invalid = ((i, _invalid_xpath(parsed[i][0], effective[i], parsed[i][1])) for i in missing)
    first = next(((i, note) for i, note in invalid if note), None)
    if first is not None:
        return ElementNotFound(elements[first[0]], cause=first[1])
    hint = OCR_NOT_TRIED_MSG if ocr_skipped else None
    if len(missing) == 1:
        return ElementNotFound(elements[missing[0]], cause=state.last_exception, hint=hint)
    return OpticsError(Code.E0201, message=_absent([elements[i] for i in missing], rule), cause=state.last_exception, hint=hint)


def _is_unconfigured_ocr(strategy: LocatorStrategy) -> bool:
    return isinstance(strategy, TextDetectionStrategy) and strategy.text_detection is None


class ImageDetectionStrategy(LocatorStrategy):
    """Strategy for locating image elements using image detection."""

    def __init__(self, element_source: ElementSourceInterface, image_detection, strategy_manager):
        self._element_source = element_source
        self.image_detection = image_detection
        self.strategy_manager = strategy_manager

    @property
    def element_source(self) -> ElementSourceInterface:
        return self._element_source

    def _require_engine(self) -> None:
        if self.image_detection is None:
            raise OpticsError(
                Code.E0201,
                message="No image detection engine is configured",
                hint="Add an image_detection engine, for example templatematch, to config.yaml.",
            )

    def locate(self, element: str, index: int = 0) -> Optional[LocateValueWithFrame]:
        self._require_engine()
        screenshot = screen_of(self.element_source)
        found = self.image_detection.find_element(screenshot, element, index)
        if found is None:
            return None
        _, centre, bbox = found
        if centre is None:
            return None
        annotated_frame = None
        if bbox is not None and len(bbox) == 2 and bbox[0] is not None and bbox[1] is not None:
            annotated_frame = utils.annotate(screenshot.copy(), [bbox])
        return LocateValueWithFrame(utils.screenshot_point_to_window(self.element_source, screenshot, centre), annotated_frame)

    def locate_with_aoi(self, element: str, aoi_x: float, aoi_y: float, aoi_width: float, aoi_height: float, index: int = 0) -> Optional[LocateValueWithFrame]:
        """
        Locate image element within a specified Area of Interest (AOI).

        :param element: The image element to locate
        :param aoi_x: X percentage of AOI top-left corner (0-100)
        :param aoi_y: Y percentage of AOI top-left corner (0-100)
        :param aoi_width: Width percentage of AOI (0-100)
        :param aoi_height: Height percentage of AOI (0-100)
        :param index: Zero-based index when multiple matches exist (default 0)
        :return: Coordinates in the driver's window space, or (coords, annotated_frame)
        """
        self._require_engine()
        # Capture full screenshot
        full_screenshot = screen_of(self.element_source)

        # Crop screenshot to AOI
        try:
            cropped_screenshot, aoi_bounds = utils.crop_screenshot_to_aoi(
                full_screenshot, aoi_x, aoi_y, aoi_width, aoi_height
            )
        except ValueError as e:
            internal_logger.debug(f"AOI cropping failed for ImageDetectionStrategy: {e}")
            raise OpticsError(Code.E0205, message=f"Invalid AOI parameters: {e}")

        # Find element in cropped screenshot
        found = self.image_detection.find_element(cropped_screenshot, element, index)
        if found is None:
            return None
        _, centre, bbox = found

        if centre is None:
            return None

        # Adjust coordinates back to full screenshot
        try:
            adjusted_centre = utils.adjust_coordinates_for_aoi(centre, aoi_bounds)
            internal_logger.debug(f"Image element '{element}' found at AOI coordinates {centre}, adjusted to full screenshot coordinates {adjusted_centre}")
            annotated_frame = None
            if bbox is not None and len(bbox) == 2 and bbox[0] is not None and bbox[1] is not None:
                adjusted_tl = utils.adjust_coordinates_for_aoi(bbox[0], aoi_bounds)
                adjusted_br = utils.adjust_coordinates_for_aoi(bbox[1], aoi_bounds)
                annotated_frame = utils.annotate(full_screenshot.copy(), [(adjusted_tl, adjusted_br)])
            window_centre = utils.screenshot_point_to_window(self.element_source, full_screenshot, adjusted_centre)
            return LocateValueWithFrame(window_centre, annotated_frame)
        except ValueError as e:
            internal_logger.debug(f"Coordinate adjustment failed for ImageDetectionStrategy: {e}")
            raise OpticsError(Code.E0205, message=f"Coordinate adjustment failed: {e}")

    def check_elements(
        self, elements: list[str], visible: bool, frame: np.ndarray | None
    ) -> tuple[list[bool], np.ndarray | None]:
        hits = []
        annotated_frame = None
        for element in elements:
            try:
                found, marked = self.image_detection.assert_elements(frame.copy(), [element], "any")
            except RuntimeError:  # TemplateMatch reports a miss by raising
                found, marked = False, None
            hits.append(bool(found))
            if found and marked is not None:
                annotated_frame = marked
        return hits, annotated_frame

    @staticmethod
    def supports(element_type: str, element_source: ElementSourceInterface) -> bool:
        return element_type == "Image" and LocatorStrategy._is_method_implemented(element_source, "capture")


_SAME_ELEMENT_OVERLAP = 0.6
_SAME_TEXT_INSIDE = 0.9
_ASSERT_POLL_INTERVAL_S = 0.5
_VISION_INTERVAL_S = 2.0
_SAME_SCREEN_TOLERANCE = 8


def _is_vision(strategy: LocatorStrategy) -> bool:
    return isinstance(strategy, (TextDetectionStrategy, ImageDetectionStrategy))


def _run_locate(strategy: LocatorStrategy, element: str, index: int, aoi: tuple | None) -> Any:
    # A source lookup may scroll an element into view, so a vision read after it needs a new frame.
    with nullcontext() if _is_vision(strategy) else changing_screen():
        if aoi is not None:
            return strategy.locate_with_aoi(element, *aoi, index=index)
        return strategy.locate(element, index=index)


def _value_and_frame(result: Any) -> tuple[Any, Any]:
    if isinstance(result, LocateValueWithFrame):
        return result.value, result.annotated_frame
    if isinstance(result, tuple) and len(result) == 2 and (result[1] is None or hasattr(result[1], "shape")):
        return result[0], result[1]
    return result, None


def _same_screen(frame: np.ndarray, previous: np.ndarray | None) -> bool:
    return (
        previous is not None
        and frame.shape == previous.shape
        and int(cv2.absdiff(frame, previous).max()) <= _SAME_SCREEN_TOLERANCE
    )


@dataclass
class _AssertState:
    elements: list[str]
    found: dict[str, bool]
    strategies: list[LocatorStrategy]
    visible: bool
    rule: str
    deadline: float
    first_round: bool = True
    last_vision: float | None = None
    last_exception: Exception | None = None
    vision_due: bool = True
    frame: np.ndarray | None = None
    frame_ts: str | None = None
    checked_frame: np.ndarray | None = None


def _supplements_screen_elements(element_source: Any) -> bool:
    # ``is True``: a mocked or duck-typed source answers any attribute with something truthy.
    return getattr(element_source, "SUPPLEMENTS_SCREEN_ELEMENTS", False) is True


def _area(box: dict) -> float:
    return max(0, box["x2"] - box["x1"]) * max(0, box["y2"] - box["y1"])


def _shared(a: dict, b: dict) -> float:
    width = min(a["x2"], b["x2"]) - max(a["x1"], b["x1"])
    height = min(a["y2"], b["y2"]) - max(a["y1"], b["y1"])
    return width * height if width > 0 and height > 0 else 0.0


def _overlap(a: dict, b: dict) -> float:
    """Intersection over union of two ``{x1, y1, x2, y2}`` boxes."""
    shared = _shared(a, b)
    union = _area(a) + _area(b) - shared
    return shared / union if union > 0 else 0.0


def _native_container(entry: dict) -> bool:
    """A compact entry says so in ``act``; a full one only in its native attributes."""
    extra = entry.get("extra") if isinstance(entry.get("extra"), dict) else {}
    return (
        "scroll" in (entry.get("act") or [])
        or str(extra.get("scrollable")).lower() == "true"
        or str(extra.get("class") or "").endswith("WebView")
    )


def merge_screen_elements(base: List[dict], added: List[dict]) -> List[dict]:
    """``base`` plus ``added``, dropping ``base`` entries an ``added`` one mirrors; native scroll containers stay.

    UiAutomator2 and XCUITest mirror a page's accessibility nodes, so one button can arrive from both sources;
    XCUITest sizes a mirrored text to its words, so a same-label box inside a web one is a mirror too.
    """
    shown = [
        entry for entry in added
        if isinstance(entry, dict) and isinstance(entry.get("bounds"), dict) and not entry.get("offscreen")
    ]

    def mirrors(entry: dict, web: dict) -> bool:
        box, web_box = entry["bounds"], web["bounds"]
        if _overlap(box, web_box) >= _SAME_ELEMENT_OVERLAP:
            return True
        text = entry.get("text")
        return bool(text) and text == web.get("text") and _shared(box, web_box) >= _SAME_TEXT_INSIDE * _area(box)

    def mirrored(entry: Any) -> bool:
        if not isinstance(entry, dict) or not isinstance(entry.get("bounds"), dict):
            return False
        if _native_container(entry):
            return False
        return any(mirrors(entry, web) for web in shown)

    return [entry for entry in base if not mirrored(entry)] + list(added)


class PagesourceStrategy:
    def __init__(self, element_source: ElementSourceInterface):
        self.element_source: ElementSourceInterface = element_source

    def capture_pagesource(self) -> Optional[Tuple[str, str]]:
        """
        Capture pagesource and timestamp from the element source.
        Returns:
            Optional[Tuple[str, str]]: (page_source, timestamp) or None
        """
        try:
            result = self.element_source.get_page_source()
            if result is None:
                raise OpticsError(Code.E0403, message="Invalid pagesource captured")
            page_source, timestamp = result
            return (str(page_source), str(timestamp))
        except OpticsError:
            raise
        except Exception as e:
            raise OpticsError(Code.E0403, message=f"Invalid pagesource captured: {plain(e)}") from e

    def get_interactive_elements(self, filter_config: Optional[List[str]] = None, compact: bool = False) -> List[dict]:
        """Retrieve interactive elements from the element source.

        ``compact`` is forwarded only to sources whose signature declares it. An
        out-of-tree source built against the earlier
        ``get_interactive_elements(filter_config)`` contract keeps working; it just
        cannot answer the compact projection, so it returns its full list.
        """

        if self._source_accepts_compact():
            elements_dict = self.element_source.get_interactive_elements(filter_config, compact=compact)
        else:
            elements_dict = self.element_source.get_interactive_elements(filter_config)
        if elements_dict is not None:
            return elements_dict
        raise NotImplementedError("Interactive elements retrieval failed.")

    def _source_accepts_compact(self) -> bool:
        """Whether the source's extraction method accepts the ``compact`` keyword."""
        method = getattr(self.element_source, "get_interactive_elements", None)
        if method is None:
            return False
        try:
            parameters = inspect.signature(method).parameters
        except (TypeError, ValueError):
            return False
        return "compact" in parameters or any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parameters.values()
        )

    @staticmethod
    def supports(element_source: ElementSourceInterface) -> bool:
        return LocatorStrategy._is_method_implemented(element_source, "get_page_source")


class ScreenshotStrategy:
    def __init__(self, element_source: ElementSourceInterface):
        self.element_source: ElementSourceInterface = element_source

    def capture(self) -> Optional[np.ndarray]:
        try:
            screenshot = screen_of(self.element_source)
        except Exception as e:
            if _is_blind(e):
                raise
            internal_logger.debug(f"Error capturing screenshot: {e}")
            raise OpticsError(Code.E0303, message=SCREENSHOT_FAILED_MSG, cause=e)
        if screenshot is not None and not utils.is_black_screen(screenshot):
            return screenshot
        held = _held_frames.get()
        if held:
            held.pop(id(self.element_source), None)
        internal_logger.warning("Invalid screenshot captured: black screen detected.")
        raise OpticsError(
            Code.E0303, message="The screenshot is black"
        )

    @staticmethod
    def supports(element_source: ElementSourceInterface) -> bool:
        return LocatorStrategy._is_method_implemented(element_source, "capture")

class StrategyFactory:
    """Factory for creating locator strategies with priority ordering."""
    def __init__(self, text_detection, image_detection, strategy_manager):
        self.text_detection = text_detection
        self.image_detection = image_detection
        self.strategy_manager = strategy_manager
        self._registry = [
            (XPathStrategy, "XPath", {"strategy_manager": self.strategy_manager}, 1),
            (TextElementStrategy, "Text", {"strategy_manager": self.strategy_manager}, 2),
            (TextDetectionStrategy, "Text", {"text_detection": self.text_detection, "strategy_manager": self.strategy_manager}, 3),
            (ImageDetectionStrategy, "Image", {"image_detection": self.image_detection, "strategy_manager": self.strategy_manager}, 4),
        ]

    def create_strategies(self, element_source: ElementSourceInterface) -> List[LocatorStrategy]:
        strategies = [
            (cls(element_source, **args), priority)
            for cls, etype, args, priority in self._registry
            if cls.supports(etype, element_source)
        ]
        strategies.sort(key=lambda x: x[1])  # Sort by priority value
        return [strategy for strategy, _ in strategies]

class PagesourceFactory:
    def __init__(self):
        self._registry = [(PagesourceStrategy, {})]

    def create_strategies(self, element_source: ElementSourceInterface) -> List[PagesourceStrategy]:
        return [cls(element_source, **args) for cls, args in self._registry if cls.supports(element_source)]


class ScreenshotFactory:
    def __init__(self):
        self._registry = [(ScreenshotStrategy, {})]

    def create_strategies(self, element_source: ElementSourceInterface) -> List[ScreenshotStrategy]:
        return [cls(element_source, **args) for cls, args in self._registry if cls.supports(element_source)]


_UNKNOWN_SHARED_RESOURCE = ("unknown_shared", 0)
_MAX_LOCATE_WORKERS = 8
_ABANDONED_WAIT_S = 5.0
_ResourceToken = tuple[str, int]


class LocateResult:
    """Wrapper for location results from a strategy."""

    def __init__(
        self,
        value: object | Tuple[int, int],
        strategy: LocatorStrategy,
        annotated_frame: Optional[Any] = None,
    ):
        self.value = value
        self.strategy = strategy
        self.annotated_frame = annotated_frame
        self.is_coordinates = isinstance(value, tuple)


def _driver_resource_tokens(driver: Any) -> frozenset[_ResourceToken]:
    """Audited resource tokens for ``driver``, failing closed to a shared token when unknown."""
    if driver is None:
        return frozenset({_UNKNOWN_SHARED_RESOURCE})
    reader = getattr(driver, "locate_resource_tokens", None)
    if not callable(reader):
        return frozenset({_UNKNOWN_SHARED_RESOURCE})
    tokens = reader()
    if not tokens:
        return frozenset({_UNKNOWN_SHARED_RESOURCE})
    return frozenset(tokens)


def _vision_engine_tokens(strategy: LocatorStrategy) -> frozenset[_ResourceToken]:
    engine = (
        getattr(strategy, "text_detection", None)
        if isinstance(strategy, TextDetectionStrategy)
        else getattr(strategy, "image_detection", None)
    )
    if engine is None:
        return frozenset()
    instances = engine.instances if isinstance(engine, InstanceFallback) else [engine]
    return frozenset(("vision_engine", id(inst)) for inst in instances if inst is not None)


def _source_hardware_tokens(source: Any) -> frozenset[_ResourceToken]:
    tokens: list[_ResourceToken] = []
    for label, attr in (("webcam", "webcam"), ("sock", "sock"), ("lens", "_lens")):
        obj = getattr(source, attr, None)
        if obj is not None:
            tokens.append((label, id(obj)))
    return frozenset(tokens)


def _is_thread_safe_locate(source: Any) -> bool:
    return getattr(source, "THREAD_SAFE_LOCATE", False) is True


def _source_driver_resources(source: Any) -> frozenset[_ResourceToken]:
    """Concrete source, driver, and hardware resources touched when a lookup accesses ``source``."""
    return (
        frozenset({("source", id(source))})
        | _driver_resource_tokens(getattr(source, "driver", None))
        | _source_hardware_tokens(source)
    )


def _is_precapturable_vision(strategy: LocatorStrategy) -> bool:
    if not _is_vision(strategy) or _is_unconfigured_ocr(strategy):
        return False
    if isinstance(strategy, ImageDetectionStrategy) and strategy.image_detection is None:
        return False
    # Appium vision lookups still invoke driver.get_window_size() inside locate().
    return not utils.is_appium_source(strategy.element_source)


def _locate_affinity_resources(
    strategy: LocatorStrategy, rank: int, pre_captured_ids: set[int]
) -> tuple[frozenset[_ResourceToken], frozenset[_ResourceToken]]:
    """Return ``(exclusive_tokens, shared_read_tokens)`` for concurrent locate partitioning.

    Two strategies may overlap only when neither holds an exclusive token touched by the other.
    Two audited ``THREAD_SAFE_LOCATE`` lookups on the same driver share only ``shared_read_tokens``
    and may overlap; an ordinary lookup on that driver holds exclusive tokens and serializes with them.
    """
    source = strategy.element_source
    if _is_vision(strategy):
        engine_tokens = _vision_engine_tokens(strategy)
        if id(source) in pre_captured_ids and not utils.is_appium_source(source):
            return engine_tokens or frozenset({("vision_lane", rank)}), frozenset()
        return engine_tokens | _source_driver_resources(source), frozenset()
    driver_tokens = _driver_resource_tokens(getattr(source, "driver", None))
    if _is_thread_safe_locate(source):
        # Unaudited drivers fail closed as exclusive even when a source opts into THREAD_SAFE_LOCATE.
        if _UNKNOWN_SHARED_RESOURCE in driver_tokens:
            return driver_tokens, frozenset()
        return frozenset(), driver_tokens | _source_hardware_tokens(source)
    return _source_driver_resources(source), frozenset()


def _quiescence_resources(strategy: LocatorStrategy, pre_captured_ids: set[int]) -> frozenset[_ResourceToken]:
    """Resources held while ``strategy.locate()`` is in flight that must quiesce before an overlapping action.

    Unlike ``_locate_affinity_resources``, ``THREAD_SAFE_LOCATE=True`` never strips driver identity
    here because concurrent lookup safety does not imply driver actions are thread-safe.
    Appium vision sources also retain driver resources because ``screenshot_point_to_window``
    calls ``driver.get_window_size()`` during ``locate()``.
    """
    source = strategy.element_source
    if _is_vision(strategy) and id(source) in pre_captured_ids and not utils.is_appium_source(source):
        return frozenset()
    return _source_driver_resources(source)


def _action_resources(strategy: LocatorStrategy) -> frozenset[_ResourceToken]:
    """Driver resources mutated when executing an action on a result from ``strategy``."""
    return _driver_resource_tokens(getattr(strategy.element_source, "driver", None))


def _resources_conflict(a: frozenset[_ResourceToken], b: frozenset[_ResourceToken]) -> bool:
    """True when two resource sets may overlap; unknown ownership conflicts with any non-empty set."""
    if not a or not b:
        return False
    if _UNKNOWN_SHARED_RESOURCE in a or _UNKNOWN_SHARED_RESOURCE in b:
        return True
    return bool(a & b)


@dataclass
class _LocateLane:
    lane_id: int
    entries: list[tuple[int, LocatorStrategy]]
    quiescence_resources: frozenset[_ResourceToken]
    state_lock: threading.Lock = field(default_factory=threading.Lock)
    done_event: threading.Event = field(default_factory=threading.Event)
    idle_event: threading.Event = field(default_factory=threading.Event)
    pause_event: threading.Event = field(default_factory=threading.Event)
    wake_event: threading.Event = field(default_factory=threading.Event)

    def __post_init__(self) -> None:
        # A queued lane is idle until a worker actually starts a lookup step.
        self.idle_event.set()

    def request_pause(self) -> None:
        with self.state_lock:
            if not self.done_event.is_set():
                self.pause_event.set()

    def begin_step(
        self,
        cancel_event: threading.Event,
        result_queue: queue.Queue["_LaneEvent"],
        deadline: Optional[float],
    ) -> bool:
        """Wait while paused, then mark this lane active; return False when cancelled or expired."""
        while True:
            with self.state_lock:
                if cancel_event.is_set() or (deadline is not None and time.monotonic() >= deadline):
                    self.idle_event.set()
                    return False
                if not self.pause_event.is_set():
                    self.idle_event.clear()
                    return True
                self.wake_event.clear()
                was_busy = not self.idle_event.is_set()
                self.idle_event.set()
            if was_busy:
                result_queue.put(_LaneEvent(kind="lane_parked", lane_id=self.lane_id))
            self.wake_event.wait()

    def end_step(self, result_queue: queue.Queue["_LaneEvent"]) -> None:
        """Mark the current lookup finished and notify the caller if a pause was requested."""
        with self.state_lock:
            self.idle_event.set()
            paused = self.pause_event.is_set()
        if paused:
            result_queue.put(_LaneEvent(kind="lane_parked", lane_id=self.lane_id))

    def park_if_paused(
        self,
        cancel_event: threading.Event,
        result_queue: queue.Queue["_LaneEvent"],
        deadline: Optional[float],
    ) -> bool:
        """Park while ``pause_event`` is set; return False when cancelled or expired."""
        while True:
            with self.state_lock:
                if cancel_event.is_set() or (deadline is not None and time.monotonic() >= deadline):
                    self.idle_event.set()
                    return False
                if not self.pause_event.is_set():
                    return True
                self.wake_event.clear()
                self.idle_event.set()
            result_queue.put(_LaneEvent(kind="lane_parked", lane_id=self.lane_id))
            self.wake_event.wait()

    def resume(self) -> None:
        with self.state_lock:
            if not self.done_event.is_set():
                self.pause_event.clear()
                self.wake_event.set()

    def cancel_wake(self) -> None:
        with self.state_lock:
            self.wake_event.set()

    def finish(self) -> None:
        with self.state_lock:
            self.idle_event.set()
            self.done_event.set()


@dataclass(frozen=True)
class _LaneEvent:
    kind: str  # "hit" | "miss" | "outside_aoi" | "error" | "lane_parked" | "lane_done"
    lane_id: int
    rank: int = -1
    strategy: Optional[LocatorStrategy] = None
    result: Optional[LocateResult] = None
    error: Optional[Exception] = None
    epoch: int = 0


@dataclass
class _ConcurrentState:
    lanes: dict[int, _LocateLane]
    active_lane_ids: set[int]
    result_queue: queue.Queue[_LaneEvent]
    cancel_event: threading.Event
    deadline: Optional[float]
    pre_captured_ids: set[int] = field(default_factory=set)
    ready_hits: list[tuple[int, int, LocateResult, int]] = field(default_factory=list)
    native_mutated_resources: set[_ResourceToken] = field(default_factory=set)
    screen_epoch: int = 0
    yielded: bool = False
    last_error: Optional[Exception] = None
    blind: Optional[Exception] = None
    timed_out: bool = False

    def remaining(self) -> Optional[float]:
        if self.deadline is None:
            return None
        return max(0.0, self.deadline - time.monotonic())


def _partition_lanes(ranked: list[tuple[int, LocatorStrategy]], pre_captured_ids: set[int]) -> list[_LocateLane]:
    """Group strategies into connected components over locate-affinity resources."""
    n = len(ranked)
    parent = list(range(n))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    exclusive_owner: dict[_ResourceToken, int] = {}
    shared_readers: dict[_ResourceToken, list[int]] = {}
    unknown_indices: list[int] = []
    non_precaptured_indices: list[int] = []
    for idx, (rank, strategy) in enumerate(ranked):
        exclusive_tokens, shared_tokens = _locate_affinity_resources(strategy, rank, pre_captured_ids)
        if not (_is_vision(strategy) and id(strategy.element_source) in pre_captured_ids and not utils.is_appium_source(strategy.element_source)):
            non_precaptured_indices.append(idx)
        if _UNKNOWN_SHARED_RESOURCE in exclusive_tokens:
            unknown_indices.append(idx)
        for token in exclusive_tokens:
            owner = exclusive_owner.setdefault(token, idx)
            union(owner, idx)
            for reader_idx in shared_readers.get(token, ()):
                union(idx, reader_idx)
        for token in shared_tokens:
            shared_readers.setdefault(token, []).append(idx)
            if token in exclusive_owner:
                union(idx, exclusive_owner[token])

    # Unknown ownership fails closed against every non-precaptured strategy, not just other unknowns.
    if unknown_indices:
        anchor = unknown_indices[0]
        for idx in non_precaptured_indices:
            union(anchor, idx)

    groups: dict[int, list[int]] = {}
    for idx in range(n):
        groups.setdefault(find(idx), []).append(idx)

    lanes: list[_LocateLane] = []
    for lane_id, members in enumerate(groups.values()):
        entries = [ranked[i] for i in members]
        quiescence: set[_ResourceToken] = set()
        for i in members:
            _, strat = ranked[i]
            quiescence.update(_quiescence_resources(strat, pre_captured_ids))
        lanes.append(_LocateLane(lane_id=lane_id, entries=entries, quiescence_resources=frozenset(quiescence)))
    return lanes


def _copy_frame(frame: Any) -> Any:
    return frame.copy() if isinstance(frame, np.ndarray) else frame


class StrategyManager:
    def __init__(
        self, element_source: InstanceFallback[ElementSourceInterface], text_detection, image_detection,
        annotate_assertions: bool = True,
        parallel_locate: bool = False,
        locate_timeout: Optional[float] = None,
    ):
        # Defensive: always wrap in InstanceFallback if not already
        if not isinstance(element_source, InstanceFallback):
            element_source = InstanceFallback([element_source])
        if locate_timeout is not None and (
            isinstance(locate_timeout, bool)
            or not isinstance(locate_timeout, (int, float))
            or not math.isfinite(locate_timeout)
            or locate_timeout <= 0
        ):
            raise ValueError("locate_timeout must be a finite positive number when provided.")
        self.element_source = element_source
        # A screenshot per passed assertion is only worth its transfer when it gets saved.
        self.annotate_assertions = annotate_assertions
        self.parallel_locate = bool(parallel_locate)
        self.locate_timeout = float(locate_timeout) if locate_timeout is not None else None
        self._inflight_lock = threading.Lock()
        self._inflight_cond = threading.Condition(self._inflight_lock)
        self._inflight_lanes: list[tuple[frozenset[_ResourceToken], threading.Event]] = []
        self.locator_factory = StrategyFactory(text_detection, image_detection, strategy_manager=self)
        self.screenshot_factory = ScreenshotFactory()
        self.pagesource_factory = PagesourceFactory()
        self.locator_strategies = self._build_locator_strategies()
        self.screenshot_strategies = self._build_screenshot_strategies()
        self.pagesource_strategies = self._build_pagesource_strategies()
        self.screen_element_supplements = self._build_screen_element_supplements()

    def _build_locator_strategies(self) -> List[LocatorStrategy]:
        strategies = []
        for instance in self.element_source.instances:
            strategies.extend(self.locator_factory.create_strategies(instance))
        return strategies

    def _build_screenshot_strategies(self) -> Set[ScreenshotStrategy]:
        strategies = set()
        for instance in self.element_source.instances:
            strategies.update(self.screenshot_factory.create_strategies(instance))
        return strategies

    def _build_pagesource_strategies(self) -> Set[PagesourceStrategy]:
        strategies = set()
        for instance in self.element_source.instances:
            if not _supplements_screen_elements(instance):
                strategies.update(self.pagesource_factory.create_strategies(instance))
        return strategies

    def _build_screen_element_supplements(self) -> List[PagesourceStrategy]:
        return [
            PagesourceStrategy(instance)
            for instance in self.element_source.instances
            if _supplements_screen_elements(instance)
            and LocatorStrategy._is_method_implemented(instance, "get_interactive_elements")
        ]

    def _validate_aoi(
        self, aoi_x: Optional[float], aoi_y: Optional[float],
        aoi_width: Optional[float], aoi_height: Optional[float]
    ) -> bool:
        """Validate AOI params; if any is set, all must be set. Return True if using AOI."""
        aoi_params = [aoi_x, aoi_y, aoi_width, aoi_height]
        use_aoi = any(p is not None for p in aoi_params)
        if use_aoi and not all(p is not None for p in aoi_params):
            raise OpticsError(
                Code.E0205,
                message="All AOI parameters (aoi_x, aoi_y, aoi_width, aoi_height) must be provided together",
            )
        if use_aoi:
            execution_logger.info(f"Using AOI: x={aoi_x}%, y={aoi_y}%, width={aoi_width}%, height={aoi_height}%")
        return use_aoi

    def _within_aoi(
        self, strategy: "LocatorStrategy", value: Any,
        aoi_x: float, aoi_y: float, aoi_width: float, aoi_height: float,
    ) -> bool:
        """True if a located WebElement's centre, or a located point, lies inside the AOI rectangle.

        Filters matches from strategies that ignore the AOI (accessibility/XPath, and sources returning
        screen coordinates), comparing the centre as a window percentage. Fails open when bbox/window
        is unknown. A centre-point test, so it can disagree with a ``locate_with_aoi`` OCR/image crop
        at the AOI edge.
        """
        element_source = getattr(strategy, "element_source", None)
        if isinstance(value, tuple):
            centre_x, centre_y = value
        else:
            if element_source is None or not hasattr(element_source, "get_bbox_for_element"):
                return True
            try:
                bbox = element_source.get_bbox_for_element(value)
            except Exception:  # noqa: BLE001 - best-effort; fall back to not filtering
                return True
            if bbox is None:
                return True
            (x1, y1), (x2, y2) = bbox
            centre_x, centre_y = (x1 + x2) / 2, (y1 + y2) / 2
        window = utils._window_size_from_source(element_source)
        if window is None:
            return True
        win_w, win_h = window
        if win_w <= 0 or win_h <= 0:
            return True
        cx = centre_x / win_w * 100
        cy = centre_y / win_h * 100
        inside = aoi_x <= cx <= aoi_x + aoi_width and aoi_y <= cy <= aoi_y + aoi_height
        if not inside:
            internal_logger.debug(
                f"Element centre ({cx:.1f}%, {cy:.1f}%) outside AOI "
                f"[{aoi_x},{aoi_y},{aoi_width},{aoi_height}]; skipping match."
            )
        return inside

    def _evaluate_strategy_locate(
        self,
        strategy: "LocatorStrategy",
        element: str,
        use_aoi: bool,
        aoi_x: Optional[float],
        aoi_y: Optional[float],
        aoi_width: Optional[float],
        aoi_height: Optional[float],
        index: int,
    ) -> tuple[str, Optional[LocateResult]]:
        """Run one strategy without tracer side effects; returns ``(status, result)``."""
        locate_with_aoi = getattr(strategy, "locate_with_aoi", None)
        aoi = (aoi_x, aoi_y, aoi_width, aoi_height) if use_aoi and locate_with_aoi is not None else None
        result = _run_locate(strategy, element, index, aoi)
        if result is None:
            return "miss", None
        value, annotated_frame = _value_and_frame(result)
        # Strategy can't scope to the AOI itself (accessibility/XPath/web) — enforce
        # it here so an out-of-AOI match falls through to an AOI-capable strategy.
        if (
            use_aoi and locate_with_aoi is None
            and not self._within_aoi(strategy, value, aoi_x, aoi_y, aoi_width, aoi_height)
        ):
            return "outside_aoi", None
        return "hit", LocateResult(value, strategy, annotated_frame=annotated_frame)

    def _try_strategy_locate(
        self,
        strategy: "LocatorStrategy",
        element: str,
        element_type: str,
        use_aoi: bool,
        aoi_x: Optional[float],
        aoi_y: Optional[float],
        aoi_width: Optional[float],
        aoi_height: Optional[float],
        index: int,
    ) -> Optional[LocateResult]:
        """Run one strategy; return LocateResult on success, None on skip; raise on failure."""
        if not strategy.supports(element_type, strategy.element_source) or not strategy.can_assert(element):
            return None
        try:
            status, locate_result = self._evaluate_strategy_locate(
                strategy, element, use_aoi, aoi_x, aoi_y, aoi_width, aoi_height, index
            )
            if status == "outside_aoi":
                execution_tracer.log_attempt(strategy, element, "fail", error="match outside AOI")
                return None
            if locate_result is None:
                return None
            execution_tracer.log_attempt(strategy, element, "success")
            return locate_result
        except Exception as e:
            execution_tracer.log_attempt(strategy, element, "fail", error=str(e))
            internal_logger.debug(f"Strategy {strategy.__class__.__name__} failed: {e}")
            raise

    @property
    def sees_screen(self) -> bool:
        return bool(self.element_source.instances)

    def require_screen(self) -> None:
        if not self.sees_screen:
            raise OpticsError(Code.E0501, message=NO_SCREEN_MSG)

    def locate(self, element: str, aoi_x=None, aoi_y=None, aoi_width=None, aoi_height=None, index: int = 0) -> Generator[LocateResult, None, None]:
        self.require_screen()
        effective_element, text_only = utils.parse_text_only_prefix(element)
        if not text_only:
            effective_element = utils.resolve_locator(effective_element)
        element_type = utils.determine_element_type(element)
        internal_logger.info(f"Locating element: {element} of type: {element_type}...")
        use_aoi = self._validate_aoi(aoi_x, aoi_y, aoi_width, aoi_height)
        deadline = time.monotonic() + self.locate_timeout if self.locate_timeout is not None else None

        if self.parallel_locate:
            yield from self._locate_parallel(
                element, effective_element, element_type, text_only, use_aoi, aoi_x, aoi_y, aoi_width, aoi_height, index,
                deadline=deadline,
            )
            return

        yield from self._locate_sequential(
            element, effective_element, element_type, text_only, use_aoi, aoi_x, aoi_y, aoi_width, aoi_height, index,
            deadline=deadline,
        )

    def _locate_sequential(
        self, element: str, effective_element: str, element_type: str, text_only: bool,
        use_aoi: bool, aoi_x, aoi_y, aoi_width, aoi_height, index: int,
        deadline: Optional[float] = None,
    ) -> Generator[LocateResult, None, None]:
        yielded = False
        timed_out = False
        last_error: Exception | None = None
        blind: Exception | None = None
        for strategy in self._locate_strategies(text_only):
            if deadline is not None and time.monotonic() >= deadline:
                timed_out = True
                break
            if not self._await_reserved_resources(_source_driver_resources(strategy.element_source), deadline):
                timed_out = True
                break
            execution_logger.debug(f"Trying strategy: {type(strategy).__name__} for element: {effective_element}")
            try:
                locate_result = self._try_strategy_locate(
                    strategy, effective_element, element_type, use_aoi, aoi_x, aoi_y, aoi_width, aoi_height, index
                )
            except Exception as e:
                raise_if_session_dead(e)
                # A missing OCR engine explains nothing when a native lookup also ran.
                if text_only or not _is_unconfigured_ocr(strategy):
                    last_error = e
                blind = e if _is_blind(e) else blind
                if deadline is not None and time.monotonic() >= deadline:
                    timed_out = True
                    break
                continue
            if locate_result:
                yielded = True
                yield locate_result
            if deadline is not None and time.monotonic() >= deadline:
                timed_out = True
                break
        if not yielded:
            if timed_out:
                self._raise_locate_timeout(element, effective_element, element_type, text_only, blind)
            hint = self._ocr_not_tried_hint(element_type, text_only)
            raise blind or _not_found(element, effective_element, text_only, last_error, hint)

    def _register_inflight_lane(self, lane: _LocateLane) -> None:
        if not lane.quiescence_resources:
            return
        with self._inflight_lock:
            self._inflight_lanes = [
                (res, evt) for res, evt in self._inflight_lanes if not evt.is_set()
            ]
            self._inflight_lanes.append((lane.quiescence_resources, lane.done_event))

    def _release_inflight_lane(self, lane: _LocateLane) -> None:
        with self._inflight_lock:
            self._inflight_lanes = [
                (res, evt) for res, evt in self._inflight_lanes if evt is not lane.done_event and not evt.is_set()
            ]
            self._inflight_cond.notify_all()

    def _await_reserved_resources(
        self,
        required: frozenset[_ResourceToken],
        deadline: Optional[float] = None,
        exclude_events: Optional[set[int]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> bool:
        """Wait until no abandoned locate lane holds resources conflicting with ``required``."""
        if not required:
            return True
        effective_deadline = deadline if deadline is not None else time.monotonic() + _ABANDONED_WAIT_S
        excluded = exclude_events or set()
        with self._inflight_cond:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    return False
                self._inflight_lanes = [
                    (res, evt) for res, evt in self._inflight_lanes if not evt.is_set()
                ]
                if not any(
                    id(evt) not in excluded and _resources_conflict(res, required)
                    for res, evt in self._inflight_lanes
                ):
                    return True
                remaining = effective_deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._inflight_cond.wait(timeout=remaining)

    def _precapture_vision_frames(
        self, ranked: list[tuple[int, LocatorStrategy]], target_source_ids: set[int], deadline: Optional[float] = None
    ) -> tuple[dict[int, Any], Optional[Exception], bool]:
        frames: dict[int, Any] = {}
        blind: Optional[Exception] = None
        if not target_source_ids:
            return frames, blind, False
        for _, strategy in ranked:
            if not _is_precapturable_vision(strategy):
                continue
            source = strategy.element_source
            sid = id(source)
            if sid not in target_source_ids or sid in frames:
                continue
            if deadline is not None and time.monotonic() >= deadline:
                return frames, blind, True
            if not self._await_reserved_resources(_source_driver_resources(source), deadline):
                return frames, blind, True
            try:
                frame = screen_of(source)
            except Exception as e:
                raise_if_session_dead(e)
                internal_logger.debug("Pre-capture failed for %s: %s", type(source).__name__, e)
                if _is_blind(e):
                    blind = e
                if deadline is not None and time.monotonic() >= deadline:
                    return frames, blind, True
                continue
            if frame is not None:
                frames[sid] = frame
            if deadline is not None and time.monotonic() >= deadline:
                return frames, blind, True
        return frames, blind, False

    def _run_lane(
        self,
        lane: _LocateLane,
        lane_frames: dict[int, Any],
        effective_element: str,
        use_aoi: bool,
        aoi_x: Optional[float],
        aoi_y: Optional[float],
        aoi_width: Optional[float],
        aoi_height: Optional[float],
        index: int,
        cancel_event: threading.Event,
        result_queue: queue.Queue[_LaneEvent],
        deadline: Optional[float] = None,
        exclude_events: Optional[set[int]] = None,
    ) -> None:
        try:
            if lane.quiescence_resources and not self._await_reserved_resources(
                lane.quiescence_resources, deadline, exclude_events=exclude_events, cancel_event=cancel_event
            ):
                if not cancel_event.is_set() and lane.entries:
                    rank0, strat0 = lane.entries[0]
                    result_queue.put(_LaneEvent(
                        kind="error", lane_id=lane.lane_id, rank=rank0, strategy=strat0,
                        error=TimeoutError("Driver busy with an abandoned locate operation"),
                    ))
                return
            for pos, (rank, strategy) in enumerate(lane.entries):
                if not lane.begin_step(cancel_event, result_queue, deadline):
                    return
                hit = self._run_lane_step(
                    lane, lane_frames, rank, strategy, effective_element, use_aoi,
                    aoi_x, aoi_y, aoi_width, aoi_height, index, cancel_event, result_queue,
                    park_after_hit=pos + 1 < len(lane.entries),
                )
                lane.end_step(result_queue)
                if hit and pos + 1 < len(lane.entries) and not lane.park_if_paused(cancel_event, result_queue, deadline):
                    return
        finally:
            lane.finish()
            self._release_inflight_lane(lane)
            result_queue.put(_LaneEvent(kind="lane_done", lane_id=lane.lane_id))

    def _run_lane_step(
        self,
        lane: _LocateLane,
        lane_frames: dict[int, Any],
        rank: int,
        strategy: LocatorStrategy,
        effective_element: str,
        use_aoi: bool,
        aoi_x: Optional[float],
        aoi_y: Optional[float],
        aoi_width: Optional[float],
        aoi_height: Optional[float],
        index: int,
        cancel_event: threading.Event,
        result_queue: queue.Queue[_LaneEvent],
        park_after_hit: bool = False,
    ) -> bool:
        # Bind an isolated per-step frame map so changing_screen() in another step cannot drop it,
        # and capture lazily inside the lane for vision sources not pre-captured on the caller thread.
        sid = id(strategy.element_source)
        step_token = None
        try:
            if _is_vision(strategy) and _is_precapturable_vision(strategy):
                if sid not in lane_frames:
                    captured = strategy.element_source.capture()
                    if captured is not None:
                        lane_frames[sid] = _copy_frame(captured)
                if sid in lane_frames:
                    step_token = _held_frames.set({sid: _copy_frame(lane_frames[sid])})
            status, locate_result = self._evaluate_strategy_locate(
                strategy, effective_element, use_aoi, aoi_x, aoi_y, aoi_width, aoi_height, index
            )
        except Exception as exc:
            if not cancel_event.is_set():
                result_queue.put(_LaneEvent(kind="error", lane_id=lane.lane_id, rank=rank, strategy=strategy, error=exc))
            else:
                internal_logger.debug("Cancelled strategy %s raised: %s", type(strategy).__name__, exc)
            return False
        finally:
            if step_token is not None:
                _held_frames.reset(step_token)
        if cancel_event.is_set():
            return False
        if status == "hit" and park_after_hit:
            lane.request_pause()
        result_queue.put(_LaneEvent(kind=status, lane_id=lane.lane_id, rank=rank, strategy=strategy, result=locate_result))
        return status == "hit"

    def _consume_lane_event(
        self, event: _LaneEvent, state: _ConcurrentState, effective_element: str, text_only: bool
    ) -> None:
        if event.kind == "lane_parked":
            return
        if event.kind == "lane_done":
            state.active_lane_ids.discard(event.lane_id)
            return
        strategy = event.strategy
        if strategy is not None and not _is_vision(strategy):
            state.native_mutated_resources.update(_source_driver_resources(strategy.element_source))
        if event.kind == "hit" and event.result is not None:
            execution_tracer.log_attempt(strategy, effective_element, "success")
            heapq.heappush(state.ready_hits, (event.rank, event.lane_id, event.result, -1))
        elif event.kind == "outside_aoi":
            execution_tracer.log_attempt(strategy, effective_element, "fail", error="match outside AOI")
        elif event.kind == "error" and event.error is not None:
            execution_tracer.log_attempt(strategy, effective_element, "fail", error=str(event.error))
            internal_logger.debug("Strategy %s failed: %s", type(strategy).__name__, event.error)
            raise_if_session_dead(event.error)
            if text_only or not _is_unconfigured_ocr(strategy):
                state.last_error = event.error
            if _is_blind(event.error):
                state.blind = event.error

    def _drain_available_events(
        self, state: _ConcurrentState, effective_element: str, text_only: bool
    ) -> None:
        while True:
            try:
                event = state.result_queue.get_nowait()
            except queue.Empty:
                return
            self._consume_lane_event(event, state, effective_element, text_only)

    def _wait_for_next_event(
        self, state: _ConcurrentState, effective_element: str, text_only: bool
    ) -> bool:
        remaining = state.remaining()
        if remaining is not None and remaining <= 0:
            state.timed_out = True
            return False
        try:
            event = state.result_queue.get(timeout=remaining)
        except queue.Empty:
            state.timed_out = True
            return False
        self._consume_lane_event(event, state, effective_element, text_only)
        self._drain_available_events(state, effective_element, text_only)
        return True

    def _conflicting_lanes(self, lane_id: int, result: LocateResult, state: _ConcurrentState) -> list[_LocateLane]:
        act_res = _action_resources(result.strategy)
        return [
            lane for lid, lane in state.lanes.items()
            if lid != lane_id
            and not lane.done_event.is_set()
            and not (lane.pause_event.is_set() and lane.idle_event.is_set())
            and _resources_conflict(lane.quiescence_resources, act_res)
        ]

    def _await_quiescence(
        self, conflicting: list[_LocateLane], state: _ConcurrentState, effective_element: str, text_only: bool
    ) -> bool:
        for lane in conflicting:
            lane.request_pause()
        while any(not lane.idle_event.is_set() for lane in conflicting):
            if not self._wait_for_next_event(state, effective_element, text_only):
                return False
        self._drain_available_events(state, effective_element, text_only)
        return True

    @staticmethod
    def _resume_quiesced(lanes: list[_LocateLane], state: _ConcurrentState, exclude_lane_id: int = -1) -> None:
        pending_hit_lanes = {lid for _, lid, _, _ in state.ready_hits}
        for lane in lanes:
            if lane.lane_id != exclude_lane_id and lane.lane_id not in pending_hit_lanes:
                lane.resume()

    @staticmethod
    def _needs_vision_revalidation(result: LocateResult, validated_epoch: int, state: _ConcurrentState) -> bool:
        if not _is_vision(result.strategy):
            return False
        if state.screen_epoch > 0 and validated_epoch < state.screen_epoch:
            return True
        return (
            validated_epoch < 0
            and id(result.strategy.element_source) in state.pre_captured_ids
            and _resources_conflict(
                frozenset(state.native_mutated_resources), _source_driver_resources(result.strategy.element_source)
            )
        )

    def _revalidate_stale_vision(
        self,
        lane_id: int,
        result: LocateResult,
        state: _ConcurrentState,
        effective_element: str,
        use_aoi: bool,
        aoi_x: Optional[float],
        aoi_y: Optional[float],
        aoi_width: Optional[float],
        aoi_height: Optional[float],
        index: int,
    ) -> tuple[Optional[LocateResult], list[_LocateLane]]:
        strategy = result.strategy
        src_res = _source_driver_resources(strategy.element_source)
        quiesce = [
            lane for lid, lane in state.lanes.items()
            if lid != lane_id
            and not lane.done_event.is_set()
            and not (lane.pause_event.is_set() and lane.idle_event.is_set())
            and _resources_conflict(lane.quiescence_resources, src_res)
        ]
        if quiesce and not self._await_quiescence(quiesce, state, effective_element, False):
            return None, quiesce
        remaining = state.remaining()
        if remaining is not None and remaining <= 0:
            state.timed_out = True
            return None, quiesce
        try:
            with changing_screen():
                status, fresh = self._evaluate_strategy_locate(
                    strategy, effective_element, use_aoi, aoi_x, aoi_y, aoi_width, aoi_height, index
                )
        except Exception as exc:
            execution_tracer.log_attempt(strategy, effective_element, "fail", error=str(exc))
            raise_if_session_dead(exc)
            state.last_error = exc
            if _is_blind(exc):
                state.blind = exc
            self._resume_quiesced(quiesce, state, exclude_lane_id=lane_id)
            return None, []
        if status == "hit" and fresh is not None:
            execution_tracer.log_attempt(strategy, effective_element, "success")
            return fresh, quiesce
        if status == "outside_aoi":
            execution_tracer.log_attempt(strategy, effective_element, "fail", error="match outside AOI")
        self._resume_quiesced(quiesce, state, exclude_lane_id=lane_id)
        return None, []

    def _next_safe_hit(
        self,
        state: _ConcurrentState,
        effective_element: str,
        text_only: bool,
        use_aoi: bool,
        aoi_x: Optional[float],
        aoi_y: Optional[float],
        aoi_width: Optional[float],
        aoi_height: Optional[float],
        index: int,
    ) -> Optional[tuple[int, LocateResult, list[_LocateLane]]]:
        paused_for_quiescence: list[_LocateLane] = []
        while state.ready_hits:
            rank, lane_id, result, validated_epoch = state.ready_hits[0]
            conflicting = self._conflicting_lanes(lane_id, result, state)
            if conflicting:
                paused_for_quiescence.extend(conflicting)
                if not self._await_quiescence(conflicting, state, effective_element, text_only):
                    return None
                continue
            if self._needs_vision_revalidation(result, validated_epoch, state):
                heapq.heappop(state.ready_hits)
                fresh, quiesced = self._revalidate_stale_vision(
                    lane_id, result, state, effective_element,
                    use_aoi, aoi_x, aoi_y, aoi_width, aoi_height, index,
                )
                if fresh is None:
                    if state.timed_out:
                        return None
                    state.lanes[lane_id].resume()
                    continue
                paused_for_quiescence.extend(quiesced)
                heapq.heappush(state.ready_hits, (rank, lane_id, fresh, state.screen_epoch))
                continue
            _, popped_lane_id, popped_result, _ = heapq.heappop(state.ready_hits)
            return popped_lane_id, popped_result, paused_for_quiescence
        if not state.timed_out:
            self._resume_quiesced(paused_for_quiescence, state)
        return None

    def _raise_locate_timeout(
        self, element: str, effective_element: str, element_type: str, text_only: bool, blind: Optional[Exception]
    ) -> None:
        timeout_label = f"{self.locate_timeout:g}s" if self.locate_timeout is not None else f"{_ABANDONED_WAIT_S:g}s"
        cause = TimeoutError(f"Locate timed out after {timeout_label}")
        hint = self._ocr_not_tried_hint(element_type, text_only)
        raise blind or _not_found(element, effective_element, text_only, cause, hint)

    def _locate_parallel(
        self, element: str, effective_element: str, element_type: str, text_only: bool,
        use_aoi: bool, aoi_x, aoi_y, aoi_width, aoi_height, index: int,
        deadline: Optional[float] = None,
    ) -> Generator[LocateResult, None, None]:
        ranked = [
            (rank, strat)
            for rank, strat in enumerate(self._locate_strategies(text_only))
            if strat.supports(element_type, strat.element_source) and strat.can_assert(effective_element)
        ]
        if len(ranked) <= 1:
            yield from self._locate_sequential(
                element, effective_element, element_type, text_only, use_aoi, aoi_x, aoi_y, aoi_width, aoi_height, index,
                deadline=deadline,
            )
            return

        # Pre-capture synchronously only when a frame is already cached in _held_frames or when a
        # vision source shares driver resources with a higher-priority non-vision lookup (needed so
        # both can run concurrently on that driver). Independent vision sources capture in their
        # own worker lane so a slow capture cannot consume the deadline before native lookups run.
        outer_held = _held_frames.get() or {}
        precapture_targets: set[int] = set()
        for rank, strat in ranked:
            if not _is_precapturable_vision(strat):
                continue
            sid = id(strat.element_source)
            if sid in outer_held:
                precapture_targets.add(sid)
                continue
            vis_res = _source_driver_resources(strat.element_source)
            if any(
                not _is_vision(other)
                and _resources_conflict(vis_res, _source_driver_resources(other.element_source))
                for other_rank, other in ranked
                if other_rank < rank
            ):
                precapture_targets.add(sid)

        preliminary_lanes = _partition_lanes(ranked, precapture_targets)
        if len(preliminary_lanes) <= 1:
            yield from self._locate_sequential(
                element, effective_element, element_type, text_only, use_aoi, aoi_x, aoi_y, aoi_width, aoi_height, index,
                deadline=deadline,
            )
            return

        pre_captured, pre_blind, pre_timed_out = self._precapture_vision_frames(
            ranked, precapture_targets, deadline
        )
        if pre_timed_out or (deadline is not None and time.monotonic() >= deadline):
            self._raise_locate_timeout(element, effective_element, element_type, text_only, pre_blind)

        if set(pre_captured) == precapture_targets:
            lanes = preliminary_lanes
        else:
            lanes = _partition_lanes(ranked, set(pre_captured))
        if deadline is not None and time.monotonic() >= deadline:
            self._raise_locate_timeout(element, effective_element, element_type, text_only, pre_blind)

        if len(lanes) <= 1:
            yield from self._locate_sequential(
                element, effective_element, element_type, text_only, use_aoi, aoi_x, aoi_y, aoi_width, aoi_height, index,
                deadline=deadline,
            )
            return

        cancel_event = threading.Event()
        result_queue: queue.Queue[_LaneEvent] = queue.Queue()
        state = _ConcurrentState(
            lanes={lane.lane_id: lane for lane in lanes},
            active_lane_ids={lane.lane_id for lane in lanes},
            result_queue=result_queue,
            cancel_event=cancel_event,
            deadline=deadline,
            pre_captured_ids=set(pre_captured),
            blind=pre_blind,
        )
        current_run_events = {id(lane.done_event) for lane in lanes}
        executor = ThreadPoolExecutor(max_workers=min(len(lanes), _MAX_LOCATE_WORKERS), thread_name_prefix="optics-locate")
        submitted: list[tuple[_LocateLane, Any]] = []
        try:
            for lane in lanes:
                lane_frames = {
                    id(strat.element_source): _copy_frame(pre_captured[id(strat.element_source)])
                    for _, strat in lane.entries
                    if _is_vision(strat) and id(strat.element_source) in pre_captured
                }
                self._register_inflight_lane(lane)
                fut = executor.submit(
                    self._run_lane, lane, lane_frames, effective_element, use_aoi,
                    aoi_x, aoi_y, aoi_width, aoi_height, index, cancel_event, result_queue, deadline,
                    current_run_events,
                )
                submitted.append((lane, fut))
            yield from self._stream_parallel_hits(
                state, effective_element, text_only, use_aoi, aoi_x, aoi_y, aoi_width, aoi_height, index
            )
        finally:
            cancel_event.set()
            for lane in lanes:
                lane.cancel_wake()
            with self._inflight_cond:
                self._inflight_cond.notify_all()
            for lane, fut in submitted:
                if fut.cancel():
                    lane.finish()
                    self._release_inflight_lane(lane)
            executor.shutdown(wait=False, cancel_futures=True)

        if not state.yielded:
            cause = TimeoutError(f"Locate timed out after {self.locate_timeout:g}s") if state.timed_out else state.last_error
            hint = self._ocr_not_tried_hint(element_type, text_only)
            raise state.blind or _not_found(element, effective_element, text_only, cause, hint)

    def _stream_parallel_hits(
        self,
        state: _ConcurrentState,
        effective_element: str,
        text_only: bool,
        use_aoi: bool,
        aoi_x: Optional[float],
        aoi_y: Optional[float],
        aoi_width: Optional[float],
        aoi_height: Optional[float],
        index: int,
    ) -> Generator[LocateResult, None, None]:
        while state.active_lane_ids or state.ready_hits:
            self._drain_available_events(state, effective_element, text_only)
            if not state.ready_hits:
                if not state.active_lane_ids or not self._wait_for_next_event(state, effective_element, text_only):
                    return
                continue
            picked = self._next_safe_hit(
                state, effective_element, text_only, use_aoi, aoi_x, aoi_y, aoi_width, aoi_height, index
            )
            if picked is None:
                if state.timed_out:
                    return
                continue
            lane_id, result, paused_for_quiescence = picked
            state.yielded = True
            yield result
            state.screen_epoch += 1
            self._drain_available_events(state, effective_element, text_only)
            state.lanes[lane_id].resume()
            self._resume_quiesced(paused_for_quiescence, state, exclude_lane_id=lane_id)

    def only_vision_finds(self, element: str) -> bool:
        """True when only a read of a screenshot (OCR or template matching) can find ``element``, so no lookup waits in the app."""
        _, text_only = utils.parse_text_only_prefix(element)
        element_type = utils.determine_element_type(element)
        able = [s for s in self._locate_strategies(text_only) if s.supports(element_type, s.element_source)]
        return bool(able) and all(_is_vision(s) for s in able)

    def _locate_strategies(self, text_only: bool) -> list:
        if not text_only:
            return self.locator_strategies
        return [s for s in self.locator_strategies if type(s).__name__ != "TextElementStrategy"]

    def _ocr_not_tried_hint(self, element_type: str, text_only: bool) -> str | None:
        skipped = not text_only and any(
            _is_unconfigured_ocr(s) and s.supports(element_type, s.element_source) for s in self.locator_strategies
        )
        return OCR_NOT_TRIED_MSG if skipped else None

    def assert_presence(self, elements: list, element_type: str, timeout: int = 30, rule: str = 'any'):
        """Assert elements are present -- possibly off-screen, anywhere in the page/DOM."""
        return self._assert(elements, element_type, timeout, rule, method_name="assert_elements")

    def assert_visibility(self, elements: list, element_type: str, timeout: int = 30, rule: str = 'any'):
        """Assert elements are actually rendered/visible on screen right now, not merely present."""
        return self._assert(elements, element_type, timeout, rule, method_name="assert_elements_visible")

    def _assert(self, elements: list, element_type: str, timeout: int, rule: str, method_name: str):
        """Poll every applicable strategy once per round until the rule is met or ``timeout`` runs out."""
        self.require_screen()
        rule = checked_rule(rule)
        execution_logger.info(
            f"Asserting ({method_name}) elements: {elements} with rule: {rule} and timeout: {timeout}s")

        parsed = [utils.parse_text_only_prefix(el) for el in elements]
        effective_elements = [element if text_only else utils.resolve_locator(element) for element, text_only in parsed]
        text_only = any(flag for _, flag in parsed)
        strategies = [
            s for s in self._assertion_strategies(element_type, method_name, text_only)
            if any(s.can_assert(e) for e in effective_elements)
        ]
        covered = [e for e in effective_elements if any(s.can_assert(e) for s in strategies)]
        if not covered or (rule == "all" and len(covered) < len(effective_elements)):
            raise NoLocatorSource(
                Code.E0201,
                message=f"No configured element source can look for {_quoted(elements)}",
                hint="Add an element source, or OCR or image detection, to config.yaml that reads this kind of locator.",
            )
        native = [s for s in strategies if not _is_unconfigured_ocr(s)]
        ocr_skipped = not text_only and 0 < len(native) < len(strategies)
        if ocr_skipped:
            # OCR with no engine fails at once, and its error would hide the native lookups' miss.
            strategies = native

        state = _AssertState(
            elements, dict.fromkeys(effective_elements, False), strategies,
            visible=method_name == "assert_elements_visible", rule=rule, deadline=time.monotonic() + timeout,
        )
        while state.strategies:
            round_start = time.monotonic()
            result = self._assert_round(state)
            if result is not None:
                return result
            state.first_round = False
            now = time.monotonic()
            if now >= state.deadline:
                break
            time.sleep(min(max(0.0, round_start + _ASSERT_POLL_INTERVAL_S - now), state.deadline - now))

        for strategy in state.strategies:
            execution_tracer.log_attempt(strategy, str(elements), "fail", error="Elements not found.")
        raise _assert_miss(elements, parsed, effective_elements, state, rule, ocr_skipped)

    def _assertion_strategies(self, element_type: str, method_name: str, text_only: bool) -> list[LocatorStrategy]:
        """Locator strategies in config order, then one vision strategy per kind: they all read the same frame."""
        usable = [
            s for s in self.locator_strategies
            if self._can_strategy_assert_elements(s, element_type, method_name)
            and not (text_only and isinstance(s, TextElementStrategy))
        ]
        vision: dict[type, LocatorStrategy] = {}
        for strategy in usable:
            if _is_vision(strategy):
                vision.setdefault(type(strategy), strategy)
        return [s for s in usable if not _is_vision(s)] + list(vision.values())

    def _assert_round(self, state: _AssertState) -> tuple[bool, str, np.ndarray | None] | None:
        """Give each strategy one look at the elements still pending; the result once the rule is met."""
        state.frame = None
        state.vision_due = self._vision_due(state)
        checked = False
        for strategy in state.strategies.copy():
            pending = self._due_pending(strategy, state)
            if not pending:
                continue
            if checked and not state.first_round and time.monotonic() >= state.deadline:
                return None
            vision = _is_vision(strategy)
            frame = self._round_frame(state) if vision else None
            if vision and frame is None:
                continue
            checked = True
            result = self._check_with(strategy, pending, frame, state)
            if result is not None:
                return result
        return None

    @staticmethod
    def _due_pending(strategy: LocatorStrategy, state: _AssertState) -> list[str]:
        if _is_vision(strategy) and not state.vision_due:
            return []
        return [e for e, hit in state.found.items() if not hit and strategy.can_assert(e)]

    @staticmethod
    def _vision_due(state: _AssertState) -> bool:
        """Vision waits out its interval only while a cheaper strategy still looks for every pending element."""
        if state.last_vision is None or time.monotonic() - state.last_vision >= _VISION_INTERVAL_S:
            return True
        cheap = [s for s in state.strategies if not _is_vision(s)]
        return any(not any(s.can_assert(e) for s in cheap) for e, hit in state.found.items() if not hit)

    def _round_frame(self, state: _AssertState) -> np.ndarray | None:
        """The screenshot all vision strategies share this round; None when it cannot be taken or was already read."""
        if state.frame is None:
            started, timestamp = time.monotonic(), utils.get_timestamp()
            try:
                frame = self._vision_frame()
            except OpticsError as e:
                # A camera that sees nothing ends the wait only when no other lookup is left to pass it.
                if not _is_blind(e) or all(_is_vision(s) for s in state.strategies):
                    raise
                state.last_exception, frame = e, None
            if frame is None or _same_screen(frame, state.checked_frame):
                state.vision_due = False
                if frame is not None:
                    state.last_vision = started
                return None
            state.frame = state.checked_frame = frame
            state.last_vision, state.frame_ts = started, timestamp
        return state.frame

    def _vision_frame(self) -> np.ndarray | None:
        try:
            return self.capture_screenshot()
        except OpticsError as e:
            if e.code == Code.E0106 or _is_blind(e):
                raise
            return None

    def _check_with(
        self, strategy: LocatorStrategy, pending: list[str], frame: np.ndarray | None, state: _AssertState
    ) -> tuple[bool, str, np.ndarray | None] | None:
        try:
            hits, annotated_frame = strategy.check_elements(pending, state.visible, frame)
        except Exception as e:
            raise_if_session_dead(e)
            execution_tracer.log_attempt(strategy, str(state.elements), "fail", error=str(e))
            state.last_exception = e
            state.strategies.remove(strategy)
            return None
        timestamp = state.frame_ts if frame is not None else utils.get_timestamp()
        hit_elements = [element for element, hit in zip(pending, hits) if hit]
        for element in hit_elements:
            state.found[element] = True
        if not (any if state.rule == "any" else all)(state.found.values()):
            return None
        execution_tracer.log_attempt(strategy, str(state.elements), "success")
        if annotated_frame is None:
            annotated_frame = strategy._annotated_screen(hit_elements)
        return True, timestamp, annotated_frame

    def _can_strategy_assert_elements(self, strategy, element_type: str, method_name: str = "assert_elements") -> bool:
        """Check if strategy can assert elements for the given element type."""
        if not strategy.supports(element_type, strategy.element_source):
            return False
        if method_name == "assert_elements_visible" and isinstance(strategy, (XPathStrategy, TextElementStrategy)):
            return LocatorStrategy._is_method_implemented(strategy.element_source, "assert_elements_visible")
        return True

    def capture_screenshot(self) -> Optional[np.ndarray]:
        """Capture a screenshot using the available strategies."""
        self.require_screen()
        execution_logger.debug("Capturing screenshot using available strategies.")
        last_error: Exception | None = None
        blind: Exception | None = None
        for strategy in self.screenshot_strategies:
            try:
                if not self._await_reserved_resources(_source_driver_resources(strategy.element_source)):
                    raise OpticsError(Code.E0303, message="Driver busy with an abandoned locate operation")
                img = strategy.capture()
                execution_tracer.log_attempt(strategy, "screenshot", "success")
                return img
            except Exception as e:
                execution_tracer.log_attempt(strategy, "screenshot", "fail", error=str(e))
                raise_if_session_dead(e)
                last_error = e
                blind = e if _is_blind(e) else blind
        if blind is not None:
            raise blind
        internal_logger.debug("No screenshot captured.")
        raise OpticsError(Code.E0303, message=SCREENSHOT_FAILED_MSG, cause=last_error)

    def capture_screenshot_bytes(self) -> bytes:
        """Return the current screen as encoded PNG bytes.

        Delegates to :meth:`ElementSourceInterface.capture_screenshot_bytes` on each
        strategy's source. Backends with a native encoded path (Appium, Playwright,
        Selenium) override that method for efficiency; others encode the numpy frame
        via the default base-class implementation.
        """
        self.require_screen()
        last_error: Exception | None = None
        for strategy in self.screenshot_strategies:
            source = strategy.element_source
            try:
                if not self._await_reserved_resources(_source_driver_resources(source)):
                    raise OpticsError(Code.E0303, message="Driver busy with an abandoned locate operation")
                data = source.capture_screenshot_bytes()
                if data:
                    execution_tracer.log_attempt(strategy, "screenshot_bytes", "success")
                    return data
            except Exception as e:
                execution_tracer.log_attempt(strategy, "screenshot_bytes", "fail", error=str(e))
                internal_logger.debug(
                    "Screenshot bytes via %s failed: %s", source.__class__.__name__, e)
                raise_if_session_dead(e)
                last_error = e
        if last_error is not None and _is_blind(last_error):
            raise last_error
        raise OpticsError(
            Code.E0303, message=SCREENSHOT_FAILED_MSG, cause=last_error
        )

    def capture_pagesource(self) -> Optional[Tuple[str, str]]:
        return self.capture_pagesource_from()[0]

    def capture_pagesource_from(self) -> Tuple[Optional[Tuple[str, str]], ElementSourceInterface]:
        """The page source and the element source that gave it."""
        self.require_screen()
        last_error: Exception | None = None
        for strategy in self.pagesource_strategies:
            try:
                return strategy.capture_pagesource(), strategy.element_source
            except Exception as e:
                internal_logger.debug(
                    f"Pagesource capture failed with {strategy.__class__.__name__}: {e}")
                raise_if_session_dead(e)
                last_error = e
        internal_logger.debug("No pagesource captured.")
        raise OpticsError(Code.E0403, message="Could not read the page source", cause=last_error)

    @staticmethod
    def _can_strategy_get_interactive_elements(strategy: "PagesourceStrategy") -> bool:
        """Whether this strategy's source implements interactive-element extraction.

        A source belongs in ``pagesource_strategies`` if it can return a page source,
        which is a weaker capability than extracting elements from one: AppiumFindElement
        supports the former and unconditionally raises on the latter. Screening those out
        up front keeps the extraction path from paying for -- and logging -- a failure
        that is knowable from the source itself, rather than discovering it per call.
        """
        return LocatorStrategy._is_method_implemented(
            strategy.element_source, "get_interactive_elements"
        )

    def _read_text_rows(self) -> Optional[List[dict]]:
        """The first source's OCR rows that read, for a setup where no source lists elements; None without OCR."""
        readers = [s for s in self.locator_strategies if isinstance(s, TextDetectionStrategy) and s.text_detection is not None]
        if not readers:
            return None
        last_error: Exception | None = None
        read = False
        for strategy in readers:
            try:
                rows = strategy.screen_elements()
            except Exception as e:
                internal_logger.debug(f"OCR read no rows from {strategy.element_source.__class__.__name__}: {e}")
                raise_if_session_dead(e)
                last_error = _kept_error(last_error, e)
                continue
            if rows:
                return rows
            read = True
        if read or last_error is None:
            return []
        raise last_error

    def _text_rows_or_error(self) -> Tuple[Optional[List[dict]], Optional[Exception]]:
        """The OCR rows, or the error that stopped them; a camera that cannot see the screen raises as is."""
        try:
            return self._read_text_rows(), None
        except Exception as e:
            internal_logger.debug(f"OCR read no screen elements: {e}")
            raise_if_session_dead(e)
            if _is_blind(e):
                raise
            return None, e

    def get_interactive_elements(self, filter_config: Optional[List[str]] = None, compact: bool = False) -> List[dict]:
        """Interactive elements of the screen: the first source that lists them, plus what every supplementing source adds."""
        self.require_screen()
        applicable_strategies = [
            s for s in self.pagesource_strategies
            if self._can_strategy_get_interactive_elements(s)
        ]
        elements: Optional[List[dict]] = None
        last_error: Exception | None = None
        for strategy in applicable_strategies:
            try:
                elements = strategy.get_interactive_elements(filter_config, compact=compact)
                break
            except Exception as e:
                internal_logger.debug(
                    f"Failed to retrieve interactive elements with {strategy.__class__.__name__}: {e}")
                raise_if_session_dead(e)
                last_error = e
        for supplement in self.screen_element_supplements:
            try:
                added = supplement.get_interactive_elements(filter_config, compact=compact)
            except Exception as e:
                internal_logger.debug(
                    f"{supplement.element_source.__class__.__name__} added no screen elements: {e}")
                raise_if_session_dead(e)
                continue
            if elements is not None or added:
                elements = merge_screen_elements(elements or [], added)
        if elements is None and not applicable_strategies and not self.screen_element_supplements:
            elements, last_error = self._text_rows_or_error()
        if elements is not None:
            return elements
        internal_logger.debug("No interactive elements retrieved.")
        raise OpticsError(
            Code.E0202, message="Could not list the elements on the screen", cause=last_error
        )


def boxed_frame(
    frame: np.ndarray,
    element_source: Any,
    read_bboxes: Callable[[], List[Optional[Tuple[Tuple[int, int], Tuple[int, int]]]]],
) -> Optional[np.ndarray]:
    """``frame`` with the boxes ``read_bboxes`` gives drawn on it, or None when there is none.

    The boxes are evidence for a verdict already made, so a failure to read them never fails the keyword.
    """
    try:
        bboxes = [b for b in read_bboxes() if b is not None]
    except Exception as e:
        raise_if_session_dead(e)
        internal_logger.debug(f"Reading element bounds for the screenshot failed: {e}")
        return None
    if not bboxes:
        return None
    return utils.annotate(frame.copy(), utils.scale_bboxes_for_screenshot(bboxes, element_source, frame))


def _kept_error(kept: Exception | None, new: Exception) -> Exception:
    """The error to report when no source reads: a blind camera's, else the latest."""
    return kept if kept is not None and _is_blind(kept) else new

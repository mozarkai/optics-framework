from abc import ABC, abstractmethod
import ast
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
import inspect
import textwrap
import time
from typing import Callable, Iterator, List, NamedTuple, Sequence, Tuple, Generator, Optional, Any
import cv2
import numpy as np
from optics_framework.common.driver_interface import AlertButton
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.elementsource_interface import ElementSourceInterface
from optics_framework.common import keyword_outcome, poll_wait, utils
from optics_framework.common.ocr_probe import OcrProbe, ScreenHit, region_unchanged
from optics_framework.common.logging_config import internal_logger, execution_logger
from optics_framework.common.execution_tracer import execution_tracer
from optics_framework.engines.vision_models.base_methods import match_and_annotate
from optics_framework.common.error import Code, ElementNotFound, OpticsError, plain
from optics_framework.common.error_detection import extract_visible_text
from optics_framework.common.session_liveness import raise_if_session_dead
from optics_framework.common.text_match import TextMatch, find_text, same_label
from optics_framework.common.visual_detection import locate_visual_element

# Constants
TEXT_DETECTION_NOT_AVAILABLE_MSG = "No text detection (OCR) engine is configured."
# The class of a screen row read by OCR, which knows only the text and where it is.
OCR_TEXT_CLASS = "Text"
SCREENSHOT_FAILED_MSG = "Could not take a screenshot"
# Below this, OCR is guessing at an icon or a mark; such a guess is not listed as a screen row.
OCR_ROW_MIN_CONFIDENCE = 0.2
# A hit with no box from the engine is checked on a square this far around its point.
_NO_BOX_HALF_PX = 20
OCR_NOT_TRIED_MSG = "OCR is off, so text that shows only in images was not searched. Add a text_detection engine to config.yaml to search it."
NO_SCREEN_MSG = (
    "No elements_sources entry is enabled, so Optics cannot see the screen. "
    "Add one (for example camera_screenshot) to find elements, check them or take screenshots."
)

_held_frames: ContextVar[dict[int, Any] | None] = ContextVar("held_frames", default=None)
# Held under this key, never a source's id: a token each drop replaces, so ``read_again`` sees a move with no frame held.
_MOVED = -1
_view_held: ContextVar[bool] = ContextVar("view_held", default=False)
_alerts_in_locate: ContextVar[bool] = ContextVar("alerts_in_locate", default=False)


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
    if held is not None:
        held.clear()
        held[_MOVED] = object()


@contextmanager
def holding_view() -> Iterator[None]:
    """Inside, a source that scrolls an element into view to find it leaves the screen where it is, and misses an
    element outside it, so what it finds is on the screen together with what was found before."""
    token = _view_held.set(True)
    try:
        yield
    finally:
        _view_held.reset(token)


def view_held() -> bool:
    """Whether a lookup must leave the screen where it is (``holding_view``)."""
    return _view_held.get()


@contextmanager
def including_alerts(enabled: bool = True) -> Iterator[None]:
    """Inside, ``StrategyManager.locate`` includes (or excludes when ``enabled`` is False) system alert buttons."""
    token = _alerts_in_locate.set(enabled)
    try:
        yield
    finally:
        _alerts_in_locate.reset(token)


def held_frames() -> dict[int, Any]:
    """The frames held now, by source, to tell later with ``read_again`` whether a lookup took new ones."""
    return dict(_held_frames.get() or {})


def read_again(before: dict[int, Any]) -> bool:
    """Whether a source's frame has been taken, replaced or dropped since ``before`` was held."""
    now = _held_frames.get() or {}
    return now.keys() != before.keys() or any(now[source] is not frame for source, frame in before.items())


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


class ScreenText(NamedTuple):
    """Visible text read from the current screen, with whichever raw artifact produced it."""
    text: str
    timestamp: str | None = None
    page_source: str | None = None
    frame: Optional[np.ndarray] = None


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
        """Locates an element: an element handle, ``(x, y)`` coordinates, a ``LocateValueWithFrame`` (vision strategies), or ``None`` when not found."""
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
        """Determines if this strategy supports the given element type and source."""
        pass

    @staticmethod
    def _is_method_implemented(element_source: ElementSourceInterface, method_name: str) -> bool:
        """Whether the source has ``method_name`` and no statement of it raises NotImplementedError."""
        if not hasattr(element_source, method_name):
            return False
        method = getattr(element_source, method_name)
        if inspect.isabstract(method):
            return False
        try:
            tree = ast.parse(textwrap.dedent(inspect.getsource(method)))
        except (OSError, TypeError, SyntaxError):
            return True
        return not any(isinstance(node, ast.Raise) and ast.unparse(node).startswith("raise NotImplementedError") for node in ast.walk(tree))

    def _annotated_screen(self, elements: list[str]) -> np.ndarray | None:
        """The current screen with ``elements`` boxed, when captures are saved and a screenshot can be taken."""
        strategy_manager = getattr(self, '_strategy_manager', None)
        if strategy_manager is None or not strategy_manager.annotate_assertions:
            return None
        try:
            frame = strategy_manager.capture_screenshot()
        except Exception as e:
            if _gives_no_screen(e):
                internal_logger.debug("No screenshot for an assertion: %s", e)
            else:
                internal_logger.exception("Failed to capture screenshot for an assertion: %s", e)
            frame = None
        if frame is None:
            return None
        read = getattr(self.element_source, "get_element_bboxes", None)
        boxed = boxed_frame(frame, self.element_source, lambda: read(elements)) if read else None
        return frame.copy() if boxed is None else boxed


class _DirectLocatorStrategy(LocatorStrategy):
    """Strategy that delegates locate and assertions directly to the element source."""

    _element_types: tuple[str, ...] = ()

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

    @classmethod
    def supports(cls, element_type: str, element_source: ElementSourceInterface) -> bool:
        return element_type in cls._element_types and LocatorStrategy._is_method_implemented(element_source, "locate")


class XPathStrategy(_DirectLocatorStrategy):
    """Strategy for locating elements via XPath."""

    _element_types = ("XPath",)


class TextElementStrategy(_DirectLocatorStrategy):
    """Strategy for locating text, CSS and class elements directly via the element source."""

    _element_types = ("Text", "CSS", "Class")


def _supports_alerts(driver: Any) -> bool:
    """Whether ``driver`` exposes out-of-band system alerts (``read_alert`` and ``answer_alert``)."""
    supports = getattr(driver, "supports", None)
    return callable(supports) and supports("read_alert") is True and supports("answer_alert") is True


def _matching_alert_buttons(buttons: Sequence[str], target: str) -> list[str]:
    """Buttons on the open alert matching ``target`` (exact first, then normalized via ``same_label``)."""
    wanted = utils.without_prefix(target, "text=")
    if not wanted.strip():
        return []
    return [b for b in buttons if b == wanted] or [b for b in buttons if same_label(b, wanted)]


class _DriverAlertSource(ElementSourceInterface):
    """Minimal source anchor binding a ``SystemAlertStrategy`` to its concrete driver."""


class SystemAlertStrategy(LocatorStrategy):
    """Strategy for locating buttons on a system alert outside the app's page source through the driver."""

    def __init__(self, element_source: ElementSourceInterface, strategy_manager=None):
        self._element_source = element_source
        self._strategy_manager = strategy_manager

    @property
    def element_source(self) -> ElementSourceInterface:
        return self._element_source

    def _read_alert(self) -> Optional[tuple[str, list[str]]]:
        driver = self._element_source.driver
        if not _supports_alerts(driver):
            return None
        try:
            alert = driver.read_alert()
        except Exception as e:  # noqa: BLE001 - most screens have no alert open
            raise_if_session_dead(e)
            internal_logger.debug(f"No system alert on screen: {e}")
            return None
        if not alert or len(alert) < 2:
            return None
        return str(alert[0] or ""), [str(b) for b in (alert[1] or []) if str(b).strip()]

    def _read_alert_buttons(self) -> list[str]:
        alert = self._read_alert()
        return alert[1] if alert else []

    def screen_elements(self, filter_config: Optional[List[str]] = None, compact: bool = False) -> List[dict]:
        """The open system alert's message and tappable buttons as screen elements."""
        alert = self._read_alert()
        if not alert:
            return []
        title, buttons = alert
        wanted = {f.lower() for f in (filter_config or [])}
        all_kinds = compact or not wanted or "all" in wanted
        rows: List[dict] = []
        if title.strip() and (all_kinds or "text" in wanted):
            rows.append({"text": title.strip(), "bounds": None, "act": [], "extra": {"class": "XCUIElementTypeAlert"}})
        if all_kinds or "buttons" in wanted or "interactive" in wanted:
            for button in buttons:
                rows.append({
                    "text": button,
                    "bounds": None,
                    "act": ["tap"],
                    "loc": f"text={button}",
                    "extra": {"class": "XCUIElementTypeButton"},
                })
        return rows

    def screen_text(self) -> str:
        """The open system alert's message and button labels, one line each."""
        alert = self._read_alert()
        if not alert:
            return ""
        return "\n".join(filter(None, (" ".join(part.split()) for part in (alert[0], *alert[1]))))

    def locate(self, element: str, index: int = 0) -> Optional[AlertButton]:
        buttons = self._read_alert_buttons()
        if not buttons:
            return None
        matches = _matching_alert_buttons(buttons, element)
        return AlertButton(matches[index]) if 0 <= index < len(matches) else None

    def check_elements(
        self, elements: list[str], visible: bool, frame: np.ndarray | None
    ) -> tuple[list[bool], np.ndarray | None]:
        buttons = self._read_alert_buttons()
        if not buttons:
            return [False] * len(elements), None
        return [bool(_matching_alert_buttons(buttons, el)) for el in elements], None

    def can_assert(self, element: str) -> bool:
        return utils.determine_element_type(element) == "Text"

    @staticmethod
    def supports(element_type: str, element_source: ElementSourceInterface) -> bool:
        return element_type == "Text" and _supports_alerts(getattr(element_source, "driver", None))


def _valid_point(point: Any) -> bool:
    return point is not None and not (
        isinstance(point, tuple) and len(point) == 2 and point[0] is None and point[1] is None
    )


def _valid_box(bbox: Any) -> bool:
    return bbox is not None and len(bbox) == 2 and bbox[0] is not None and bbox[1] is not None


class _VisionLocatorStrategy(LocatorStrategy):
    """Shared base for screenshot-based vision strategies."""

    _aoi_label: str = ""

    def __init__(self, element_source: ElementSourceInterface, strategy_manager):
        self._element_source = element_source
        self.strategy_manager = strategy_manager

    @property
    def element_source(self) -> ElementSourceInterface:
        return self._element_source

    @abstractmethod
    def _require_engine(self) -> None:
        pass

    @abstractmethod
    def _find_in_frame(self, screenshot: Any, element: str, index: int) -> Any:
        pass

    def locate_with_aoi(
        self, element: str, aoi_x: float, aoi_y: float, aoi_width: float, aoi_height: float, index: int = 0
    ) -> Optional[LocateValueWithFrame]:
        """Locate an element within an Area of Interest (AOI).

        ``aoi_x``/``aoi_y`` (top-left corner) and ``aoi_width``/``aoi_height`` are percentages in 0-100 of the
        screenshot. The coordinates returned are in the driver's window space. Raises E0205 for an invalid AOI.
        """
        self._require_engine()
        full_screenshot = screen_of(self.element_source)
        try:
            cropped_screenshot, aoi_bounds = utils.crop_screenshot_to_aoi(
                full_screenshot, aoi_x, aoi_y, aoi_width, aoi_height
            )
        except ValueError as e:
            internal_logger.debug(f"AOI cropping failed for {type(self).__name__}: {e}")
            raise OpticsError(Code.E0205, message=f"Invalid AOI parameters: {e}")

        found = self._find_in_frame(cropped_screenshot, element, index)
        if found is None:
            return None
        _, coor, bbox = found
        if not _valid_point(coor):
            return None

        try:
            adjusted_coor = utils.adjust_coordinates_for_aoi(coor, aoi_bounds)
            internal_logger.debug(
                f"{self._aoi_label} element '{element}' found at AOI coordinates {coor}, adjusted to full screenshot coordinates {adjusted_coor}"
            )
            annotated_frame = None
            if _valid_box(bbox):
                adjusted_tl = utils.adjust_coordinates_for_aoi(bbox[0], aoi_bounds)
                adjusted_br = utils.adjust_coordinates_for_aoi(bbox[1], aoi_bounds)
                annotated_frame = utils.annotate(full_screenshot.copy(), [(adjusted_tl, adjusted_br)])
            window_coor = utils.screenshot_point_to_window(self.element_source, full_screenshot, adjusted_coor)
            return LocateValueWithFrame(window_coor, annotated_frame)
        except ValueError as e:
            internal_logger.debug(f"Coordinate adjustment failed for {type(self).__name__}: {e}")
            raise OpticsError(Code.E0205, message=f"Coordinate adjustment failed: {e}")


class TextDetectionStrategy(_VisionLocatorStrategy):
    """Strategy for locating text elements using text detection."""

    _aoi_label = "Text"

    def __init__(self, element_source: ElementSourceInterface, text_detection, strategy_manager):
        super().__init__(element_source, strategy_manager)
        self.text_detection = text_detection

    def _require_engine(self) -> None:
        if self.text_detection is None:
            raise OpticsError(Code.E0201, message=TEXT_DETECTION_NOT_AVAILABLE_MSG)

    def _find_in_frame(self, screenshot: Any, element: str, index: int) -> Any:
        return self.text_detection.find_element(screenshot, _ocr_text(element), index=index, strict=self._strict())

    def _skip_terminal_ocr(self, element: str) -> bool:
        return bool(
            self.strategy_manager
            and self.strategy_manager.has_terminal_source
            and utils.is_terminal_locator(element)
        )

    def locate(self, element: str, index: int = 0) -> Optional[LocateValueWithFrame]:
        self._require_engine()
        hit = self.read(screen_of(self.element_source), element, index)
        return self.located(hit) if hit is not None else None

    def read(self, screenshot: Any, element: str, index: int = 0) -> ScreenHit | None:
        """Where OCR finds ``element`` in ``screenshot``. Only the engine runs (on its own fallback copy), so a worker
        thread may call it without changing the caller's ``current_instance``."""
        engines = self.text_detection.model_copy() if isinstance(self.text_detection, InstanceFallback) else self.text_detection
        found = engines.find_element(screenshot, _ocr_text(element), index=index, strict=self._strict())
        if found is None:
            return None
        _, coor, bbox = found
        if not _valid_point(coor):
            return None
        has_box = _valid_box(bbox)
        box = bbox if has_box else ((coor[0] - _NO_BOX_HALF_PX, coor[1] - _NO_BOX_HALF_PX), (coor[0] + _NO_BOX_HALF_PX, coor[1] + _NO_BOX_HALF_PX))
        return ScreenHit(screenshot, coor, box, has_box)

    def located(self, hit: ScreenHit) -> LocateValueWithFrame:
        """``hit`` in the driver's window, with the frame annotated; may ask the driver, so the caller's thread runs it."""
        annotated_frame = utils.annotate(hit.frame.copy(), [hit.box]) if hit.drawn else None
        return LocateValueWithFrame(utils.screenshot_point_to_window(self.element_source, hit.frame, hit.point), annotated_frame)

    def screen_elements(self) -> List[dict]:
        """Every text OCR reads on the screen, in window coordinates and reading order, as tappable rows."""
        if self.text_detection is None:
            return []
        screenshot = screen_of(self.element_source)
        _, results = self.text_detection.detect_text(screenshot)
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
        return utils.strict_element_match(self.element_source.driver)

    def can_assert(self, element: str) -> bool:
        # The Verifier groups css= with text; OCR must not search the screen for selectors or TN3270 structured prefixes.
        return utils.determine_element_type(element) != "CSS" and not self._skip_terminal_ocr(element)

    def check_elements(
        self, elements: list[str], visible: bool, frame: np.ndarray | None
    ) -> tuple[list[bool], np.ndarray | None]:
        self._require_engine()
        texts = [None if self._skip_terminal_ocr(el) else _ocr_text(el) for el in elements]
        ocr_texts = [t for t in texts if t is not None]
        if not ocr_texts:
            return [False] * len(elements), None
        found = dict.fromkeys(ocr_texts, False)
        _, ocr_results = self.text_detection.detect_text(frame.copy())
        annotated_frame = match_and_annotate(ocr_results, ocr_texts, found, frame.copy(), self._strict())
        return [found[t] if t is not None else False for t in texts], annotated_frame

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


def _gives_no_screen(error: Exception) -> bool:
    """A screen that no retry shows: a blind camera, or a session whose screenshots are off. The error says why, so it is raised as it is."""
    return _is_blind(error) or (isinstance(error, OpticsError) and error.code == Code.E0301)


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


def _refused_locator(error: Optional[Exception]) -> Optional[OpticsError]:
    """A source's E0205: the locator itself is wrong, which "not on the screen" would hide."""
    return error if isinstance(error, OpticsError) and error.code == Code.E0205 else None


def _not_found(element: str, effective: str, text_only: bool, cause: Optional[Exception], hint: Optional[str]) -> OpticsError:
    return _refused_locator(cause) or ElementNotFound(
        element, cause=_invalid_xpath(element, effective, text_only) or cause, hint=hint
    )


def _assert_miss(
    elements: list, parsed: list, effective: list, state: "_AssertState", rule: str, ocr_skipped: bool
) -> OpticsError:
    if refused := _refused_locator(state.last_exception):
        return refused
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


def _timed(strategy: LocatorStrategy, started: float) -> None:
    """Count the time ``strategy`` spent looking, unless it has no engine and so did not look at all."""
    if _is_unconfigured_ocr(strategy) or (isinstance(strategy, ImageDetectionStrategy) and strategy.image_detection is None):
        return
    keyword_outcome.timed(strategy, time.monotonic() - started)


class ImageDetectionStrategy(_VisionLocatorStrategy):
    """Strategy for locating image elements using image detection."""

    _aoi_label = "Image"

    def __init__(self, element_source: ElementSourceInterface, image_detection, strategy_manager):
        super().__init__(element_source, strategy_manager)
        self.image_detection = image_detection

    def _require_engine(self) -> None:
        if self.image_detection is None:
            raise OpticsError(
                Code.E0201,
                message="No image detection engine is configured",
                hint="Add an image_detection engine, for example templatematch, to config.yaml.",
            )

    def _find_in_frame(self, screenshot: Any, element: str, index: int) -> Any:
        return self.image_detection.find_element(screenshot, element, index)

    def locate(self, element: str, index: int = 0) -> Optional[LocateValueWithFrame]:
        self._require_engine()
        screenshot = screen_of(self.element_source)
        found = self._find_in_frame(screenshot, element, index)
        if found is None:
            return None
        _, centre, bbox = found
        if not _valid_point(centre):
            return None
        annotated_frame = utils.annotate(screenshot.copy(), [bbox]) if _valid_box(bbox) else None
        return LocateValueWithFrame(utils.screenshot_point_to_window(self.element_source, screenshot, centre), annotated_frame)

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



class VisualDetectionStrategy(LocatorStrategy):
    """Locate one described or reference-image target in a captured frame."""

    def __init__(self, element_source: ElementSourceInterface, llm_provider=None,
                 template_resolver=None, strategy_manager=None):
        self._element_source = element_source
        self._llm_provider = llm_provider
        self._template_resolver = template_resolver
        self._strategy_manager = strategy_manager
        self._llm = None

    @property
    def element_source(self) -> ElementSourceInterface:
        return self._element_source

    def _require_llm(self):
        """Resolve the configured model only after an explicit visual locator is used."""
        if self._llm is None:
            if self._llm_provider is None:
                raise OpticsError(
                    Code.E0501,
                    message="Visual locators require a configured multimodal LLM in llm_models.",
                    hint="Enable a vision-capable provider in config.yaml before using a visual: locator.",
                )
            llm = self._llm_provider()
            if llm is None or (hasattr(llm, "instances") and not llm.instances):
                raise OpticsError(
                    Code.E0501,
                    message="No multimodal LLM is configured for visual element detection.",
                    hint="Enable a vision-capable provider in config.yaml before using a visual: locator.",
                )
            self._llm = llm
        return self._llm

    def _find(self, element: str, screenshot: np.ndarray):
        return locate_visual_element(
            self._require_llm(), screenshot, element, self._template_resolver
        )

    def _window_point(self, screenshot: np.ndarray, point: tuple[int, int]) -> tuple[int, int] | None:
        """Convert a screenshot point and reject it when it falls outside the reported driver window."""
        window_point = utils.screenshot_point_to_window(self.element_source, screenshot, point)
        window_size = utils._window_size_from_source(self.element_source)
        if window_size is not None:
            width, height = window_size
            x, y = window_point
            if not (0 <= x < width and 0 <= y < height):
                internal_logger.debug(
                    "Visual target point %s maps outside the driver window %sx%s; treating it as a miss.",
                    window_point, width, height,
                )
                return None
        return window_point

    def locate(self, element: str, index: int = 0) -> Optional[LocateValueWithFrame]:
        if index != 0:
            raise OpticsError(
                Code.E0205,
                message="Visual locators return one target; index must be 0.",
            )
        screenshot = screen_of(self.element_source)
        if screenshot is None:
            return None
        found = self._find(element, screenshot)
        if found is None:
            return None
        centre, bbox = found
        annotated = utils.annotate(screenshot.copy(), [bbox])
        window_point = self._window_point(screenshot, centre)
        if window_point is None:
            return None
        return LocateValueWithFrame(window_point, annotated)

    def locate_with_aoi(
        self,
        element: str,
        aoi_x: float,
        aoi_y: float,
        aoi_width: float,
        aoi_height: float,
        index: int = 0,
    ) -> Optional[LocateValueWithFrame]:
        """Locate a visual target inside a cropped Area of Interest."""
        if index != 0:
            raise OpticsError(
                Code.E0205,
                message="Visual locators return one target; index must be 0.",
            )

        full_screenshot = screen_of(self.element_source)
        if full_screenshot is None:
            return None

        try:
            cropped_screenshot, aoi_bounds = utils.crop_screenshot_to_aoi(
                full_screenshot, aoi_x, aoi_y, aoi_width, aoi_height
            )
        except ValueError as e:
            internal_logger.debug("AOI cropping failed for VisualDetectionStrategy: %s", e)
            raise OpticsError(Code.E0205, message=f"Invalid AOI parameters: {e}")

        found = self._find(element, cropped_screenshot)
        if found is None:
            return None

        centre, bbox = found
        try:
            adjusted_centre = utils.adjust_coordinates_for_aoi(centre, aoi_bounds)
            adjusted_top_left = utils.adjust_coordinates_for_aoi(bbox[0], aoi_bounds)
            adjusted_bottom_right = utils.adjust_coordinates_for_aoi(bbox[1], aoi_bounds)
            annotated = utils.annotate(
                full_screenshot.copy(), [(adjusted_top_left, adjusted_bottom_right)]
            )
            window_point = self._window_point(full_screenshot, adjusted_centre)
            if window_point is None:
                return None
            return LocateValueWithFrame(window_point, annotated)
        except ValueError as e:
            internal_logger.debug("AOI coordinate adjustment failed for VisualDetectionStrategy: %s", e)
            raise OpticsError(Code.E0205, message=f"Coordinate adjustment failed: {e}")

    def check_elements(
        self, elements: list[str], visible: bool, frame: np.ndarray | None
    ) -> tuple[list[bool], np.ndarray | None]:
        if frame is None:
            return [False] * len(elements), None
        hits: list[bool] = []
        boxes = []
        for element in elements:
            found = self._find(element, frame)
            hits.append(found is not None)
            if found is not None:
                boxes.append(found[1])
        annotated = utils.annotate(frame.copy(), boxes) if boxes else None
        return hits, annotated

    def can_assert(self, element: str) -> bool:
        return isinstance(element, str) and element.strip().lower().startswith("visual:")

    @staticmethod
    def supports(element_type: str, element_source: ElementSourceInterface) -> bool:
        return element_type == "Visual" and LocatorStrategy._is_method_implemented(element_source, "capture")


_SAME_ELEMENT_OVERLAP = 0.6
_SAME_TEXT_INSIDE = 0.9
_ASSERT_POLL_INTERVAL_S = 0.5
_VISION_INTERVAL_S = 2.0
_SAME_SCREEN_TOLERANCE = 8


def _is_vision(strategy: LocatorStrategy) -> bool:
    return isinstance(strategy, (TextDetectionStrategy, ImageDetectionStrategy, VisualDetectionStrategy))


def _run_locate(strategy: LocatorStrategy, element: str, index: int, aoi: tuple | None) -> Any:
    # A source lookup may scroll an element into view, so a vision read after it needs a new frame.
    with nullcontext() if _is_vision(strategy) or isinstance(strategy, SystemAlertStrategy) else changing_screen():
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

    def failed(self, error: Exception) -> None:
        """Record ``error`` as the miss to report, unless a source already refused the locator."""
        self.last_exception = _refused_locator(self.last_exception) or error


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
        """The source's ``(page_source, timestamp)``; raises E0403 when the source gives none."""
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
            if _gives_no_screen(e):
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
    def __init__(self, text_detection, image_detection, strategy_manager, llm_provider=None, template_resolver=None):
        self.text_detection = text_detection
        self.image_detection = image_detection
        self.strategy_manager = strategy_manager
        self.llm_provider = llm_provider
        self.template_resolver = template_resolver
        self._registry = [
            (XPathStrategy, "XPath", {"strategy_manager": self.strategy_manager}, 1),
            (TextElementStrategy, "Text", {"strategy_manager": self.strategy_manager}, 2),
            (TextDetectionStrategy, "Text", {"text_detection": self.text_detection, "strategy_manager": self.strategy_manager}, 3),
            (ImageDetectionStrategy, "Image", {"image_detection": self.image_detection, "strategy_manager": self.strategy_manager}, 4),
            (VisualDetectionStrategy, "Visual", {
                "llm_provider": self.llm_provider,
                "template_resolver": self.template_resolver,
                "strategy_manager": self.strategy_manager,
            }, 5),
        ]

    def create_strategies(self, element_source: ElementSourceInterface) -> List[LocatorStrategy]:
        strategies = [
            (cls(element_source, **args), priority)
            for cls, etype, args, priority in self._registry
            if cls.supports(etype, element_source)
        ]
        strategies.sort(key=lambda x: x[1])  # Sort by priority value
        return [strategy for strategy, _ in strategies]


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


class StrategyManager:
    def __init__(
        self, element_source: InstanceFallback[ElementSourceInterface], text_detection, image_detection,
        annotate_assertions: bool = True,
        driver: Optional[InstanceFallback[Any]] = None,
        llm_provider: Optional[Callable[[], Any]] = None,
        template_resolver: Any = None,
    ):
        # Defensive: always wrap in InstanceFallback if not already
        if not isinstance(element_source, InstanceFallback):
            element_source = InstanceFallback([element_source])
        self.element_source = element_source
        self._driver = driver
        # A screenshot per passed assertion is only worth its transfer when it gets saved.
        self.annotate_assertions = annotate_assertions
        self.locator_factory = StrategyFactory(
            text_detection, image_detection, strategy_manager=self,
            llm_provider=llm_provider, template_resolver=template_resolver,
        )
        self.locator_strategies = self._build_locator_strategies()
        self.screenshot_strategies = self._build_screenshot_strategies()
        self.pagesource_strategies = self._build_pagesource_strategies()
        self.screen_element_supplements = self._build_screen_element_supplements()
        self.element_source.when_ended(self._release)

    def _release(self) -> None:
        self._driver = None
        self.locator_strategies, self.screen_element_supplements = [], []
        self.screenshot_strategies, self.pagesource_strategies = [], []

    def _alert_strategies(self) -> List[LocatorStrategy]:
        seen: set[int] = set()
        candidates: list[Any] = []
        for source in self.element_source.instances:
            drv = getattr(source, "driver", None)
            if drv is not None and id(drv) not in seen:
                seen.add(id(drv))
                candidates.append(drv)
        if self._driver is not None:
            drivers = self._driver.instances if isinstance(self._driver, InstanceFallback) else [self._driver]
            for drv in drivers:
                if drv is not None and id(drv) not in seen:
                    seen.add(id(drv))
                    candidates.append(drv)
        return [
            SystemAlertStrategy(_DriverAlertSource(drv), strategy_manager=self)
            for drv in candidates
            if _supports_alerts(drv)
        ]

    def _build_locator_strategies(self) -> List[LocatorStrategy]:
        strategies = []
        for instance in self.element_source.instances:
            strategies.extend(self.locator_factory.create_strategies(instance))
        alert_strategies = self._alert_strategies()
        if alert_strategies:
            # Check system alerts only after all direct page lookups, and before slower/billable vision lookups.
            insert_at = max((i + 1 for i, s in enumerate(strategies) if not _is_vision(s)), default=0)
            strategies[insert_at:insert_at] = alert_strategies
        return strategies

    def _build_screenshot_strategies(self) -> List[ScreenshotStrategy]:
        return [
            ScreenshotStrategy(instance)
            for instance in self.element_source.instances
            if ScreenshotStrategy.supports(instance)
        ]

    def _build_pagesource_strategies(self) -> List[PagesourceStrategy]:
        return [
            PagesourceStrategy(instance)
            for instance in self.element_source.instances
            if not _supplements_screen_elements(instance) and PagesourceStrategy.supports(instance)
        ]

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
        started = time.monotonic()
        try:
            locate_with_aoi = getattr(strategy, "locate_with_aoi", None)
            aoi = (aoi_x, aoi_y, aoi_width, aoi_height) if use_aoi and locate_with_aoi is not None else None
            result = _run_locate(strategy, element, index, aoi)
            if result is None:
                return None
            value, annotated_frame = _value_and_frame(result)
            # Strategy can't scope to the AOI itself (accessibility/XPath/web) — enforce
            # it here so an out-of-AOI match falls through to an AOI-capable strategy.
            if (
                use_aoi and locate_with_aoi is None
                and not self._within_aoi(strategy, value, aoi_x, aoi_y, aoi_width, aoi_height)
            ):
                execution_tracer.log_attempt(strategy, element, "fail", error="match outside AOI")
                return None
            execution_tracer.log_attempt(strategy, element, "success")
            return LocateResult(value, strategy, annotated_frame=annotated_frame)
        except Exception as e:
            execution_tracer.log_attempt(strategy, element, "fail", error=str(e))
            internal_logger.debug(f"Strategy {strategy.__class__.__name__} failed: {e}")
            raise
        finally:
            _timed(strategy, started)

    @property
    def sees_screen(self) -> bool:
        return bool(self.element_source.instances)

    def require_screen(self) -> None:
        if self.element_source.session_ended:
            raise OpticsError(Code.E0106, message="The session that held the element sources has ended.")
        if not self.sees_screen:
            raise OpticsError(Code.E0501, message=NO_SCREEN_MSG)

    def locate(
        self, element: str, aoi_x=None, aoi_y=None, aoi_width=None, aoi_height=None, index: int = 0,
        later: Sequence[str] = (),
    ) -> Generator[LocateResult, None, None]:
        """The results of each strategy for ``element``, in ladder order. A web lookup that waits for it stops waiting
        once one of ``later``, the values the step tries after this one, is on the screen."""
        self.require_screen()
        effective_element, text_only = utils.parse_text_only_prefix(element)
        if not text_only:
            effective_element = utils.resolve_locator(effective_element)
        element_type = utils.determine_element_type(element)
        internal_logger.info(f"Locating element: {element} of type: {element_type}...")
        use_aoi = self._validate_aoi(aoi_x, aoi_y, aoi_width, aoi_height)

        yielded = False
        last_error: Exception | None = None
        blind: Exception | None = None
        strategies = self._locate_strategies(text_only, effective_element)
        later = _as_looked_up(later)
        reading = _ReadDuringPolls(self, strategies, effective_element, element_type, index, use_aoi)
        for strategy in strategies:
            execution_logger.debug(f"Trying strategy: {type(strategy).__name__} for element: {effective_element}")
            try:
                with _ending_on(strategy, later):
                    locate_result = reading.look(strategy) if reading.handles(strategy) else self._try_strategy_locate(
                        strategy, effective_element, element_type, use_aoi, aoi_x, aoi_y, aoi_width, aoi_height, index
                    )
            except Exception as e:
                raise_if_session_dead(e)
                if isinstance(strategy, VisualDetectionStrategy) and not (
                    isinstance(e, OpticsError) and e.code == Code.E0201
                ):
                    raise
                last_error, blind = _missed(e, strategy, text_only, last_error, blind)
                continue
            if locate_result:
                yielded = True
                yield locate_result
                reading.hit = None  # the act on this result failed: a frame from before it must not be used after it
        if not yielded:
            hint = self._ocr_not_tried_hint(element_type, text_only)
            raise blind or _not_found(element, effective_element, text_only, last_error, hint)

    def _poll_while_reading(
        self, poller: "LocatorStrategy", ocr: "TextDetectionStrategy", element: str, element_type: str, index: int
    ) -> tuple[LocateResult | None, ScreenHit | None]:
        """The web lookup, with OCR reading the screen in its idle polls; a checked OCR hit ends the lookup early."""
        probe = OcrProbe(ocr.element_source.capture, lambda frame: ocr.read(frame, element, index))
        try:
            with poll_wait.during(probe.wait):
                found = self._try_strategy_locate(poller, element, element_type, False, None, None, None, None, index)
        except BaseException:
            probe.close()  # the step is failing or stopping: no wait for the read, no capture of a dead session
            raise
        if found:
            probe.close()
            return found, None
        probe.finish()  # a read still running is waited for, so the ladder's OCR does not read beside it
        return None, probe.hit

    @property
    def has_terminal_source(self) -> bool:
        """True when this session includes a ``tn3270_screen`` element source."""
        sources = getattr(self.element_source, "instances", None) or (self.element_source,)
        return any(getattr(src, "NAME", None) == "tn3270_screen" for src in sources)

    def only_vision_finds(self, element: str) -> bool:
        """True when only a read of a screenshot (OCR or template matching) can find ``element``, so no lookup waits in the app."""
        effective, text_only = utils.parse_text_only_prefix(element)
        element_type = utils.determine_element_type(element)
        checked = effective if text_only else element
        able = [
            s
            for s in self._locate_strategies(text_only, effective)
            if not isinstance(s, SystemAlertStrategy)
            and s.supports(element_type, s.element_source)
            and s.can_assert(checked)
        ]
        return bool(able) and all(_is_vision(s) for s in able)

    def _locate_strategies(self, text_only: bool, effective_element: str = "") -> list:
        strategies = self.locator_strategies
        if text_only or not _alerts_in_locate.get():
            strategies = [s for s in strategies if not isinstance(s, SystemAlertStrategy)]
        if text_only:
            return [s for s in strategies if type(s).__name__ != "TextElementStrategy"]
        if self.has_terminal_source and utils.is_terminal_locator(effective_element):
            return [s for s in strategies if type(s).__name__ != "TextDetectionStrategy"]
        return strategies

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
            poll_wait.round_missed()
            time.sleep(max(0.0, min(round_start + _ASSERT_POLL_INTERVAL_S, state.deadline) - time.monotonic()))

        for strategy in state.strategies:
            execution_tracer.log_attempt(strategy, str(elements), "fail", error="Elements not found.")
        raise _assert_miss(elements, parsed, effective_elements, state, rule, ocr_skipped)

    def _assertion_strategies(self, element_type: str, method_name: str, text_only: bool) -> list[LocatorStrategy]:
        """Locator strategies in config order, then one vision strategy per kind: they all read the same frame."""
        usable = [
            s for s in self.locator_strategies
            if self._can_strategy_assert_elements(s, element_type, method_name)
            and not (text_only and isinstance(s, (TextElementStrategy, SystemAlertStrategy)))
        ]
        vision: dict[type, LocatorStrategy] = {}
        for strategy in usable:
            if _is_vision(strategy):
                vision.setdefault(type(strategy), strategy)
        return [s for s in usable if not _is_vision(s)] + list(vision.values())

    def _assert_round(self, state: _AssertState) -> tuple[bool, str, np.ndarray | None, LocatorStrategy] | None:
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
                state.failed(e)
                frame = None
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
    ) -> tuple[bool, str, np.ndarray | None, LocatorStrategy] | None:
        started = time.monotonic()
        try:
            hits, annotated_frame = strategy.check_elements(pending, state.visible, frame)
        except Exception as e:
            raise_if_session_dead(e)
            if isinstance(strategy, VisualDetectionStrategy) and not (
                isinstance(e, OpticsError) and e.code == Code.E0201
            ):
                raise
            execution_tracer.log_attempt(strategy, str(state.elements), "fail", error=str(e))
            state.failed(e)
            state.strategies.remove(strategy)
            return None
        finally:
            _timed(strategy, started)
        timestamp = state.frame_ts if frame is not None else utils.get_timestamp()
        hit_elements = [element for element, hit in zip(pending, hits) if hit]
        for element in hit_elements:
            state.found[element] = True
        if not (any if state.rule == "any" else all)(state.found.values()):
            return None
        execution_tracer.log_attempt(strategy, str(state.elements), "success")
        if annotated_frame is None:
            annotated_frame = strategy._annotated_screen(hit_elements)
        return True, timestamp, annotated_frame, strategy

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
                img = strategy.capture()
                execution_tracer.log_attempt(strategy, "screenshot", "success")
                return img
            except Exception as e:
                execution_tracer.log_attempt(strategy, "screenshot", "fail", error=str(e))
                raise_if_session_dead(e)
                last_error = e
                blind = e if _gives_no_screen(e) else blind
        if blind is not None:
            raise blind
        internal_logger.debug("No screenshot captured.")
        raise OpticsError(Code.E0303, message=SCREENSHOT_FAILED_MSG, cause=last_error)

    def _ocr_detector(self) -> Any:
        detector = self.locator_factory.text_detection
        if detector is None:
            return None
        if isinstance(detector, InstanceFallback) and not detector.instances and not detector.session_ended:
            return None
        return detector

    @property
    def has_ocr(self) -> bool:
        return self._ocr_detector() is not None

    @staticmethod
    def _join_ocr_text(result: Any) -> str:
        if result is None or result[1] is None:
            raise OpticsError(Code.X0401, message="OCR returned no result for the screenshot")
        return " ".join(str(text).strip() for _, text, _ in result[1] if text and str(text).strip())

    def read_screenshot_text(self, frame: np.ndarray) -> str:
        """Read an acquired frame with the configured OCR, without capturing again."""
        detector = self._ocr_detector()
        if detector is None:
            raise OpticsError(Code.E0501, message=TEXT_DETECTION_NOT_AVAILABLE_MSG)
        try:
            result = detector.detect_text(frame)
        except OpticsError:
            raise
        except Exception as exc:
            raise_if_session_dead(exc)
            raise OpticsError(Code.X0401, message="OCR could not read the screenshot", cause=exc) from exc
        return self._join_ocr_text(result)

    def _try_pagesource_text(self) -> tuple[ScreenText | None, Exception | None]:
        if not self.pagesource_strategies:
            return None, None
        try:
            (page_source, timestamp), source = self.capture_pagesource_from()
            shown = source.get_shown_text()
        except Exception as exc:
            raise_if_session_dead(exc)
            return None, exc
        if page_source and page_source.strip():
            return ScreenText(extract_visible_text(page_source) if shown is None else shown, timestamp, page_source=page_source), None
        return None, None

    def _read_ocr_screen_text(self, on_frame: Callable[[np.ndarray], None] | None) -> ScreenText:
        frame = self.capture_screenshot()
        if frame is None:
            raise OpticsError(Code.E0303, message=SCREENSHOT_FAILED_MSG)
        if on_frame is not None:
            on_frame(frame)
        return ScreenText(self.read_screenshot_text(frame), utils.capture_time_stamp(), frame=frame)

    def _alert_text(self) -> str:
        parts = [s.screen_text() for s in self.locator_strategies if isinstance(s, SystemAlertStrategy)]
        return "\n".join(part for part in parts if part)

    def _with_alert_text(self, screen: ScreenText) -> ScreenText:
        alert_text = self._alert_text()
        if not alert_text:
            return screen
        joined = f"{screen.text}\n{alert_text}" if screen.text else alert_text
        return ScreenText(joined, screen.timestamp, page_source=screen.page_source, frame=screen.frame)

    def read_screen_text(self, *, on_frame: Callable[[np.ndarray], None] | None = None) -> ScreenText:
        """Read visible screen text from page source, falling back to screenshot OCR when no usable page source exists."""
        self.require_screen()
        page_text, page_error = self._try_pagesource_text()
        if page_text is not None:
            return self._with_alert_text(page_text)
        if self.screenshot_strategies and (self.has_ocr or not self.pagesource_strategies):
            return self._with_alert_text(self._read_ocr_screen_text(on_frame))
        if alert_text := self._alert_text():
            return ScreenText(text=alert_text)
        if page_error is not None:
            raise page_error
        return ScreenText(text="")

    def capture_screenshot_bytes(self) -> bytes:
        """Return the current screen as encoded PNG bytes.

        Delegates to :meth:`ElementSourceInterface.capture_screenshot_bytes` on each
        strategy's source. Backends with a native encoded path (Appium, Playwright,
        Selenium) override that method for efficiency; others encode the numpy frame
        via the default base-class implementation.
        """
        self.require_screen()
        last_error: Exception | None = None
        blind: Exception | None = None
        for strategy in self.screenshot_strategies:
            source = strategy.element_source
            try:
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
                blind = e if _gives_no_screen(e) else blind
        if blind is not None:
            raise blind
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

    def _alert_screen_elements(self, filter_config: Optional[List[str]] = None, compact: bool = False) -> List[dict]:
        rows: List[dict] = []
        for strategy in self.locator_strategies:
            if isinstance(strategy, SystemAlertStrategy):
                rows.extend(strategy.screen_elements(filter_config, compact=compact))
        return rows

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
        alert_elements = self._alert_screen_elements(filter_config, compact=compact)
        if alert_elements:
            elements = [*(elements or []), *alert_elements]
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


def _ending_on(strategy: "LocatorStrategy", later: Sequence[str]) -> AbstractContextManager[None]:
    """For a lookup that waits in the app, an end to the wait once one of ``later`` is on the screen of its source."""
    source = strategy.element_source
    if not later or getattr(source, "polls_for_element", False) is not True or not _session_setting(source, "fallbacks_while_waiting"):
        return nullcontext()
    return poll_wait.ending_when(lambda: _any_shown(source, later))


def _as_looked_up(values: Sequence[Any]) -> tuple[str, ...]:
    """``values`` as a source in the app looks them up (an ``id:`` as its XPath), without the ones only a screen read
    finds (an image, a ``text_only:`` value) or that name nothing."""
    looked_up = []
    for value in values:
        if not isinstance(value, str) or utils.parse_text_only_prefix(value)[1] or utils.determine_element_type(value) == "Image":
            continue
        try:
            looked_up.append(utils.resolve_locator(value))
        except OpticsError:
            continue
    return tuple(looked_up)


def _any_shown(source: ElementSourceInterface, elements: Sequence[str]) -> bool:
    try:
        return any(source.check_elements(list(elements), True))
    # A check that fails is no reason to stop waiting; a dead session is.
    except Exception as e:  # noqa: BLE001
        raise_if_session_dead(e)
        return False


def _ocr_during_polls(strategies: list, element_type: str, element: str) -> tuple[Any, Any]:
    """The web lookup that polls for a Text element and the OCR strategy after it that may read during its polls,
    or (None, None). Other lookups answer at once, so there is no wait to spend."""
    if element_type != "Text":
        return None, None
    for place, strategy in enumerate(strategies):
        if isinstance(strategy, TextElementStrategy) and getattr(strategy.element_source, "polls_for_element", False) is True \
                and _session_setting(strategy.element_source, "ocr_while_waiting") and strategy.supports(element_type, strategy.element_source):
            ocr = next((s for s in strategies[place + 1:] if isinstance(s, TextDetectionStrategy) and _reads_locally(s)
                        and s.supports(element_type, s.element_source) and s.can_assert(element)), None)
            return (strategy, ocr) if ocr is not None else (None, None)
    return None, None


def _from_screen_hit(ocr: "TextDetectionStrategy", element: str, hit: ScreenHit) -> LocateResult:
    """The OCR strategy's result from the hit it read during the web lookup's polls, without reading again."""
    value, annotated_frame = _value_and_frame(ocr.located(hit))
    execution_tracer.log_attempt(ocr, element, "success")
    return LocateResult(value, ocr, annotated_frame=annotated_frame)


def _reads_locally(strategy: "TextDetectionStrategy") -> bool:
    """A configured OCR whose engines all run on this machine: a cloud engine bills (and uploads) every read, so it
    is never read speculatively."""
    engines = getattr(strategy.text_detection, "instances", None) or [strategy.text_detection]
    return strategy.text_detection is not None and not _is_unconfigured_ocr(strategy) \
        and all(getattr(engine, "runs_locally", True) is True for engine in engines)


def _session_setting(source: Any, name: str) -> bool:
    """Whether the session of ``source`` turned on the Config flag ``name``."""
    try:
        return getattr(source.driver.event_sdk.config_handler.config, name) is True
    except AttributeError:
        return False


def _missed(error: Exception, strategy: Any, text_only: bool, last: Exception | None, blind: Exception | None
            ) -> tuple[Exception | None, Exception | None]:
    """The miss to report and the blind-camera error to raise, after ``strategy`` failed with ``error``."""
    # A missing OCR engine explains nothing when a native lookup also ran.
    if (text_only or not _is_unconfigured_ocr(strategy)) and not _refused_locator(last):
        last = error
    return last, (error if _is_blind(error) else blind)


class _ReadDuringPolls:
    """The web lookup that OCR reads beside (see ``_ocr_during_polls``) and the hit that read left for the OCR rung."""

    def __init__(self, manager: "StrategyManager", strategies: list, element: str, element_type: str, index: int, use_aoi: bool):
        self._manager, self._element, self._element_type, self._index = manager, element, element_type, index
        self.poller, self.ocr = (None, None) if use_aoi else _ocr_during_polls(strategies, element_type, element)
        self.hit: ScreenHit | None = None

    def handles(self, strategy: Any) -> bool:
        return strategy is self.poller or (strategy is self.ocr and self.hit is not None)

    def look(self, strategy: Any) -> LocateResult | None:
        if strategy is self.poller:
            found, self.hit = self._manager._poll_while_reading(self.poller, self.ocr, self._element, self._element_type, self._index)
            return found
        hit, self.hit = self.hit, None
        if _still_shown(self.ocr, hit):
            return _from_screen_hit(self.ocr, self._element, hit)
        # A lookup between the poll and here moved the screen (a scroll): read it again, as the ladder always did.
        return self._manager._try_strategy_locate(
            self.ocr, self._element, self._element_type, False, None, None, None, None, self._index
        )


def _still_shown(ocr: "TextDetectionStrategy", hit: ScreenHit) -> bool:
    """Whether a new capture still shows ``hit``'s box as it was read."""
    try:
        frame = ocr.element_source.capture()
    # A failed capture is no verdict on the session: the ladder's own read that follows gives that.
    except Exception:  # noqa: BLE001
        return False
    return region_unchanged(hit.frame, frame, hit.box)
